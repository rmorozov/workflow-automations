"""What each nightly and release contains (CT-016).

A change is in a nightly when its merged commit is an ancestor of the hash that nightly's
manifest records for the change's repo; it is in a release when a release tag of its line
contains it. Everything is read from the landing store (pipeline runs and the manifests the
log walk landed) and from local clones. Git is only asked questions: nothing is fetched,
checked out or written, so the clones are unchanged afterwards.

A missing manifest, a repo the manifest doesn't name, a missing clone or a commit the clone
doesn't have gives ``unknown``, never "not contained".
"""

from __future__ import annotations

import copy
import csv
import fnmatch
import io
import json
import os
import re
import subprocess
import xml.etree.ElementTree as ET
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path, PurePosixPath
from typing import Any

from . import model
from .ingest import logs, pipelines
from .store import LandingStore, utc_stamp

CONFIG_SCHEMA = "workflow-automations/cycle-time-containment"
CONFIG_VERSION = 1
MANIFEST_FORMATS = ("json", "repo-xml")

# Containment table: one row per merged change.
TABLE_COLUMNS = ("change", "repo", "branch", "commit", "line", "status", "tag", "tag_at", "reason")
# tagged: the first tag of `line` that contains the change. untagged: no such tag yet (for
# a trunk change `line` is empty: the next major will ship it). unknown: see `reason`.
# untracked: merged on a branch that is neither trunk nor a configured release line.
STATUSES = ("tagged", "untagged", "unknown", "untracked")
# The `reason` of an unknown row; every other status has none.
UNKNOWN_REASONS = ("no_commit", "no_clone", "missing_commit", "git_error")

_HEX = re.compile(r"[0-9a-f]{7,64}")


class ContainmentError(ValueError):
    """A configuration or a landed manifest that cannot be used."""


@dataclass(frozen=True)
class Line:
    """A release line: one major and the minors that carry its fixes."""

    name: str
    branch: str
    tags: tuple[str, ...]  # fnmatch patterns over tag names (without refs/tags/)

    def owns(self, tag: str) -> bool:
        return any(fnmatch.fnmatchcase(tag, pattern) for pattern in self.tags)


@dataclass(frozen=True)
class Config:
    definitions: pipelines.DefinitionMap
    clones: Path
    trunk: str
    lines: tuple[Line, ...]  # majors in release order
    repos: Mapping[str, Path] = field(default_factory=dict)
    manifest_format: str = "json"

    @classmethod
    def load(cls, path: Path) -> Config:
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            raise ContainmentError(f"{path}: not JSON ({exc})") from exc
        try:
            return cls.from_mapping(data, path.parent)
        except ContainmentError as exc:
            raise ContainmentError(f"{path}: {exc}") from exc

    @classmethod
    def from_mapping(cls, data: Any, base: Path) -> Config:
        """Relative clone paths are read against ``base`` (the config file's folder)."""
        if not isinstance(data, dict):
            raise ContainmentError("the configuration must be a JSON object")
        if data.get("schema") != CONFIG_SCHEMA or data.get("version") != CONFIG_VERSION:
            raise ContainmentError(f"schema must be {CONFIG_SCHEMA!r}, version {CONFIG_VERSION}")
        definitions = data.get("definitions")
        if not isinstance(definitions, dict) or "nightly" not in definitions.values():
            raise ContainmentError("definitions must map at least one definition to 'nightly'")
        try:
            definition_map = pipelines.DefinitionMap.from_mapping(definitions)
        except pipelines.IngestError as exc:
            raise ContainmentError(str(exc)) from exc
        fmt = data.get("manifest_format", "json")
        if fmt not in MANIFEST_FORMATS:
            raise ContainmentError(f"manifest_format must be one of {', '.join(MANIFEST_FORMATS)}")
        clones = _text(data.get("clones"), "clones")
        trunk = _text(data.get("trunk"), "trunk")
        raw_lines = data.get("lines")
        if not isinstance(raw_lines, list) or not raw_lines:
            raise ContainmentError("lines must be a non-empty list, majors in release order")
        lines = []
        for i, raw in enumerate(raw_lines):
            where = f"lines[{i}]"
            if not isinstance(raw, dict):
                raise ContainmentError(f"{where} must be an object")
            tags = raw.get("tags")
            if isinstance(tags, str):
                tags = [tags]
            if not isinstance(tags, list) or not tags:
                raise ContainmentError(f"{where}.tags must be a pattern or a non-empty list")
            lines.append(
                Line(
                    _text(raw.get("name"), f"{where}.name"),
                    _text(raw.get("branch"), f"{where}.branch"),
                    tuple(_text(t, f"{where}.tags") for t in tags),
                )
            )
        if len({line.name for line in lines}) != len(lines):
            raise ContainmentError("lines: names repeat")
        branches = [line.branch for line in lines] + [trunk]
        if len(set(branches)) != len(branches):
            raise ContainmentError("lines: a branch repeats, or a line uses the trunk branch")
        raw_repos = data.get("repos", {})
        if not isinstance(raw_repos, dict):
            raise ContainmentError("repos must map a repo name to its clone path")
        root = base / clones
        repos = {
            _text(name, "repos"): root / _text(path, f"repos.{name}")
            for name, path in raw_repos.items()
        }
        return cls(definition_map, root, trunk, tuple(lines), repos, fmt)

    def clone_of(self, repo: str) -> Path | None:
        """The clone of a Gerrit repo: ``repos`` first, else ``clones/<repo>``."""
        if repo in self.repos:
            return self.repos[repo]
        parts = PurePosixPath(repo).parts
        if not repo or PurePosixPath(repo).is_absolute() or ".." in parts or "." in parts:
            return None
        return self.clones.joinpath(*parts)

    def line_of_branch(self, branch: str) -> Line | None:
        return next((line for line in self.lines if line.branch == branch), None)


def _text(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ContainmentError(f"{where} must be a non-empty string")
    return value


# --- manifests ---------------------------------------------------------------------------


def parse_manifest(body: bytes, fmt: str) -> dict[str, str | None]:
    """Repo name to the hash a manifest pins, None when it pins no hash (a branch name).

    ``json``: ``{"repos": {name: hash}}`` or ``{"repos": [{"name", "revision"}]}``
    (``hash`` or ``commit`` instead of ``revision`` too). ``repo-xml``: a pinned manifest of
    the ``repo`` tool, ``<project name=... revision=...>`` with ``<default revision>``.
    """
    pairs: list[tuple[Any, Any]] = []
    if fmt == "json":
        try:
            data = json.loads(body.decode("utf-8-sig"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ContainmentError(f"not JSON ({exc})") from exc
        repos = data.get("repos") if isinstance(data, dict) else None
        if isinstance(repos, dict):
            pairs = list(repos.items())
        elif isinstance(repos, list):
            for entry in repos:
                if not isinstance(entry, dict):
                    raise ContainmentError("a repos entry is not an object")
                revision = next(
                    (entry[k] for k in ("revision", "hash", "commit") if k in entry), None
                )
                pairs.append((entry.get("name"), revision))
        else:
            raise ContainmentError("no repos object or list")
    elif fmt == "repo-xml":
        try:
            root = ET.fromstring(body)
        except ET.ParseError as exc:
            raise ContainmentError(f"not XML ({exc})") from exc
        default = root.find("default")
        fallback = default.get("revision") if default is not None else None
        pairs = [(p.get("name"), p.get("revision", fallback)) for p in root.iter("project")]
    else:
        raise ContainmentError(f"manifest format {fmt!r} is not one of {MANIFEST_FORMATS}")
    result: dict[str, str | None] = {}
    for name, revision in pairs:
        if not isinstance(name, str) or not name:
            raise ContainmentError("a repo without a name")
        pinned = revision.lower() if isinstance(revision, str) else None
        value = pinned if pinned is not None and _HEX.fullmatch(pinned) else None
        if name in result and result[name] != value:
            result[name] = None  # two hashes for one repo: can't tell which was built
        else:
            result[name] = value
    return result


@dataclass(frozen=True)
class NightlyRun:
    run: pipelines.PipelineRun
    # Repo to pinned hash (None: not pinned); None when no manifest was landed.
    repos: dict[str, str | None] | None
    # The run's directory was walked and never held a manifest: the run built nothing.
    unbuilt: bool = False


def read_nightlies(
    store: LandingStore, config: Config, as_of: str | None, problems: list[str]
) -> list[NightlyRun]:
    """Nightly runs with the repos their manifests pin, ordered by run ID.

    The manifests are those named by the newest walk of the run's directory that listed
    any, matched by hash; so a manifest the share later expired still counts.
    """
    runs, _ = pipelines.read_runs(store, config.definitions, as_of=as_of)
    nightlies = []
    for run in runs:
        if run.kind != "nightly":
            continue
        repos: dict[str, str | None] | None = None
        seen = [
            r
            for r in store.history(logs.SOURCE, logs.DIR_KIND, run.id)
            if as_of is None or r.fetched_at <= as_of
        ]
        walks = [r.json() for r in seen]
        listed = next((w["manifests"] for w in reversed(walks) if w.get("manifests")), [])
        for item in listed:
            name = f"{run.id}/{item['path']}"
            versions = [
                r
                for r in store.history(logs.SOURCE, logs.MANIFEST_KIND, name)
                if r.meta.get("sha256") == item["sha256"]
                and (as_of is None or r.fetched_at <= as_of)
            ]
            if not versions:
                problems.append(f"nightly {run.id}: manifest {item['path']} is not landed")
                continue
            try:
                pinned = parse_manifest(versions[-1].body, config.manifest_format)
            except ContainmentError as exc:
                problems.append(f"nightly {run.id}: manifest {item['path']}: {exc}")
                continue
            repos = {} if repos is None else repos
            for repo, value in pinned.items():
                if repo in repos and repos[repo] != value:
                    problems.append(f"nightly {run.id}: manifests disagree on repo {repo}")
                    value = None
                repos[repo] = value
        # A failed run usually stops before the manifest, so there is nothing to verify on.
        # Only a walk begun after the run ended, that found the directory and looked for
        # manifests without having to skip one, shows that; else it stays unknown. A partially
        # succeeded run got to its end, so its missing manifest is unknown too.
        unbuilt = (
            run.status == "completed"
            and run.finished_at is not None
            and run.result == "failed"
            and not listed
            and any(
                walk.get("found")
                and r.meta.get("manifests_searched")
                and r.meta["walk_started"] >= utc_stamp(run.finished_at)
                for r, walk in zip(seen, walks, strict=True)
            )
        )
        if unbuilt:
            problems.append(
                f"nightly {run.id}: failed without a manifest; no Bug is verified on it"
            )
        elif repos is None:
            problems.append(f"nightly {run.id}: no manifest; its containment is unknown")
        nightlies.append(NightlyRun(run, repos, unbuilt))
    return nightlies


# --- git, read only ------------------------------------------------------------------------


class Clone:
    """Questions to one local clone. Only commands that read; answers are cached."""

    # Variables that would point git at another repository than the clone's.
    _DROP = (
        "GIT_DIR",
        "GIT_WORK_TREE",
        "GIT_INDEX_FILE",
        "GIT_OBJECT_DIRECTORY",
        "GIT_ALTERNATE_OBJECT_DIRECTORIES",
        "GIT_COMMON_DIR",
        "GIT_NAMESPACE",
    )
    _ENV = {
        "GIT_OPTIONAL_LOCKS": "0",  # no opportunistic index refresh
        "GIT_TERMINAL_PROMPT": "0",
        "GIT_NO_REPLACE_OBJECTS": "1",  # ancestry of the real history only
    }

    def __init__(self, path: Path):
        self.path = path
        self._commits: dict[str, str | None] = {}
        self._ancestor: dict[tuple[str, str], bool | None] = {}
        self._tags: dict[str, list[tuple[str, int]]] = {}
        self._bases: dict[frozenset[str], str | None] = {}
        self.skipped_tags: set[str] = set()  # tags without a readable date
        self.failed = False  # a batch lookup failed: its commits are git errors, not missing
        self._walks: dict[tuple[str, frozenset[str]], dict[str, bool | None]] = {}

    @classmethod
    def open(cls, path: Path | None) -> Clone | None:
        if path is None or not path.is_dir():
            return None
        probe = cls(path)
        done = probe._git("rev-parse", "--git-dir")
        return probe if done.returncode == 0 else None

    def _git(self, *args: str, stdin: str | None = None) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(self.path), *args],
            input=stdin,
            capture_output=True,
            text=True,
            # A folder that is not a repo must not resolve to a repo above it.
            env={
                **{k: v for k, v in os.environ.items() if k not in self._DROP},
                **self._ENV,
                "GIT_CEILING_DIRECTORIES": str(self.path.parent),
            },
            check=False,
        )

    def resolve(self, commits: list[str]) -> None:
        """Look up commits in one batch; a missing or ambiguous one resolves to None."""
        todo = sorted({c for c in commits if c not in self._commits})
        if not todo:
            return
        done = self._git(
            "cat-file",
            "--batch-check=%(objectname) %(objecttype)",
            stdin="".join(f"{c}^{{commit}}\n" for c in todo),
        )
        lines = done.stdout.splitlines() if done.returncode == 0 else []
        if len(lines) != len(todo):
            self.failed = True
            lines = ["- missing"] * len(todo)
        for commit, line in zip(todo, lines, strict=True):
            full, _, kind = line.partition(" ")
            self._commits[commit] = full if kind == "commit" and _HEX.fullmatch(full) else None

    def commit(self, commit: str) -> str | None:
        self.resolve([commit])
        return self._commits[commit]

    def contained(self, head: str, commits: frozenset[str]) -> dict[str, bool | None]:
        """Which resolved commits are ancestors of ``head``, in one history walk.

        The walk is bounded below by the parents of a common ancestor of all ``commits``:
        each of them is that ancestor or a descendant of it, so none is reachable from those
        parents, and it is an ancestor of ``head`` exactly when the walk lists it. Without a
        common ancestor every commit is asked about on its own.
        """
        key = (head, commits)
        if key in self._walks:
            return self._walks[key]
        base = self._bases.get(commits)
        if base is None and commits not in self._bases:
            done = self._git("merge-base", "--octopus", *sorted(commits))
            found = done.stdout.strip() if done.returncode == 0 else ""
            base = found if _HEX.fullmatch(found) else None
            self._bases[commits] = base
        answer: dict[str, bool | None]
        if base is None:
            answer = {c: self.is_ancestor(c, head) for c in commits}
        else:
            done = self._git("rev-list", head, "--not", f"{base}^@")
            if done.returncode != 0:
                answer = dict.fromkeys(commits)
            else:
                listed = set(done.stdout.split())
                answer = {c: c in listed for c in commits}
        self._walks[key] = answer
        return answer

    def is_ancestor(self, commit: str, head: str) -> bool | None:
        """True or False, or None when git can't tell. Both must be resolved commits."""
        key = (commit, head)
        if key not in self._ancestor:
            done = self._git("merge-base", "--is-ancestor", commit, head)
            self._ancestor[key] = {0: True, 1: False}.get(done.returncode)
        return self._ancestor[key]

    def tags_containing(self, commit: str) -> list[tuple[str, int]] | None:
        """Tag names that contain a resolved commit, with each tag's creation time."""
        if commit not in self._tags:
            done = self._git(
                "for-each-ref",
                "--contains",
                commit,
                # A tag object without a tagger has no creation date: use its commit's.
                "--format=%(refname)%00%(creatordate:iso-strict)%00%(*committerdate:iso-strict)",
                "refs/tags/",
            )
            if done.returncode != 0:
                return None
            tags = []
            for line in done.stdout.splitlines():
                ref, _, dates = line.partition("\0")
                name = ref.removeprefix("refs/tags/")
                created, _, tagged_commit = dates.partition("\0")
                try:
                    stamp = datetime.fromisoformat(created or tagged_commit).astimezone(UTC)
                except ValueError:
                    self.skipped_tags.add(name)
                    continue
                tags.append((name, model.parse_time(stamp.isoformat(), name)))
            self._tags[commit] = tags
        return self._tags[commit]


# --- containment ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Merged:
    number: int
    repo: str
    branch: str
    commit: str | None  # as the input gives it


@dataclass
class Result:
    data: dict[str, Any]  # the input object with `nightlies` filled in
    table: list[dict[str, str]]
    problems: list[str] = field(default_factory=list)


def merged_changes(data: model.Input) -> list[Merged]:
    """Changes whose last ending is a merge, by number; the merge's commit if recorded."""
    found: dict[int, Merged] = {}
    for topic_id in sorted(data.topics):
        for change in data.topics[topic_id].changes:
            ends = [e for e in change.events if e.kind in ("merged", "abandoned")]
            if not ends or ends[-1].kind != "merged":
                continue
            commits = [e.commit for e in change.events if e.kind == "merged" and e.commit]
            merged = Merged(change.number, change.repo, change.branch, (commits or [None])[-1])
            found.setdefault(change.number, merged)
    return [found[n] for n in sorted(found)]


class _Clones:
    def __init__(self, config: Config):
        self.config = config
        self._open: dict[str, Clone | None] = {}

    def get(self, repo: str) -> Clone | None:
        if repo not in self._open:
            self._open[repo] = Clone.open(self.config.clone_of(repo))
        return self._open[repo]


def contain(raw: dict[str, Any], store: LandingStore, config: Config) -> Result:
    """Fill in the input's ``nightlies`` and build the containment table.

    Call outside any store run; the store is read inside one snapshot, at the input's
    ``as_of``.
    """
    data = model.load(raw)
    as_of = utc_stamp(model.format_time(data.as_of))
    problems: list[str] = []
    with store.snapshot():
        try:
            nightlies = read_nightlies(store, config, as_of, problems)
        except pipelines.IngestError as exc:
            raise ContainmentError(f"landing store: {exc}") from exc
    changes = merged_changes(data)
    clones = _Clones(config)
    commits: dict[int, str | None] = {}  # change -> full hash in its clone, None unknown
    reasons: dict[int, str] = {}
    by_repo: dict[str, list[Merged]] = {}
    for change in changes:
        by_repo.setdefault(change.repo, []).append(change)
    for repo, members in sorted(by_repo.items()):
        clone = clones.get(repo)
        if clone is not None:
            clone.resolve([m.commit for m in members if m.commit])
        for m in members:
            if m.commit is None:
                reasons[m.number] = "no_commit"
            elif clone is None:
                reasons[m.number] = "no_clone"
            elif clone.commit(m.commit) is None:
                reasons[m.number] = "git_error" if clone.failed else "missing_commit"
            commits[m.number] = None if m.number in reasons else clone.commit(m.commit)
        if clone is None and members:
            problems.append(f"repo {repo}: no clone at {config.clone_of(repo)}")
    for number, reason in sorted(reasons.items()):
        if reason == "missing_commit":
            problems.append(f"change {number}: merged commit is not in its clone")
    out = copy.deepcopy(raw)
    out["nightlies"] = [_nightly(n, changes, commits, clones, problems) for n in nightlies]
    model.load(out)  # what we write must load
    table = [
        _row(c, commits.get(c.number), reasons.get(c.number), clones, config, data.as_of)
        for c in changes
    ]
    for repo in sorted(by_repo):
        clone = clones.get(repo)
        for name in sorted(clone.skipped_tags if clone is not None else ()):
            problems.append(f"repo {repo}: tag {name} has no readable date; skipped")
    return Result(out, table, problems)


def _nightly(
    nightly: NightlyRun,
    changes: list[Merged],
    commits: dict[int, str | None],
    clones: _Clones,
    problems: list[str],
) -> dict[str, Any]:
    run = nightly.run
    entry: dict[str, Any] = {"id": run.id}
    result = run.outcome
    if run.status == "completed" and run.finished_at is not None and result is not None:
        entry["finished_at"] = run.finished_at.isoformat().replace("+00:00", "Z")
        entry["result"] = result
    elif run.status == "completed":
        problems.append(
            f"nightly {run.id}: completed with result {run.result!r}; written as still running"
        )
    if nightly.unbuilt:
        return entry
    inside: list[int] = []
    unknown: list[int] = []
    known: dict[str, frozenset[str]] = {}  # repo -> its resolved merged commits
    for change in changes:
        commit = commits.get(change.number)
        if commit is not None:
            known[change.repo] = known.get(change.repo, frozenset()) | {commit}
    for change in changes:
        answer = _in_nightly(change, nightly.repos, commits.get(change.number), clones, known)
        if answer is None:
            unknown.append(change.number)
        elif answer:
            inside.append(change.number)
    entry["changes"] = inside
    entry["unknown"] = unknown
    return entry


def _in_nightly(
    change: Merged,
    repos: dict[str, str | None] | None,
    commit: str | None,
    clones: _Clones,
    known: dict[str, frozenset[str]],
) -> bool | None:
    if commit is None or repos is None:
        return None
    head = repos.get(change.repo)
    clone = clones.get(change.repo)
    if head is None or clone is None:
        return None
    full = clone.commit(head)
    if full is None:
        return None
    return clone.contained(full, known[change.repo])[commit]


def _row(
    change: Merged,
    commit: str | None,
    reason: str | None,
    clones: _Clones,
    config: Config,
    as_of: int,
) -> dict[str, str]:
    row = {
        "change": str(change.number),
        "repo": change.repo,
        "branch": change.branch,
        "commit": change.commit or "",
        "line": "",
        "status": "",
        "tag": "",
        "tag_at": "",
        "reason": "",
    }
    own = config.line_of_branch(change.branch)
    if change.branch != config.trunk and own is None:
        row["status"] = "untracked"
        return row
    if own is not None:
        row["line"] = own.name
    tags = None
    if commit is not None:
        clone = clones.get(change.repo)
        tags = clone.tags_containing(commit) if clone is not None else None
        reason = reason or (None if tags is not None else "git_error")
    if tags is None:
        row["status"], row["reason"] = "unknown", reason or "git_error"
        return row
    # A trunk change ships with the first major whose tag contains it; a release line counts
    # only its own changes (its cherry-picks), never trunk commits it inherited.
    for line in [own] if own is not None else list(config.lines):
        # A tag made after as_of did not exist yet for this input.
        owned = sorted((at, name) for name, at in tags if line.owns(name) and at <= as_of)
        if owned:
            at, name = owned[0]
            row.update(line=line.name, status="tagged", tag=name, tag_at=model.format_time(at))
            return row
    row["status"] = "untagged"
    return row


def table_tsv(rows: list[dict[str, str]]) -> str:
    buffer = io.StringIO()
    writer = csv.DictWriter(
        buffer, TABLE_COLUMNS, delimiter="\t", lineterminator="\n", quoting=csv.QUOTE_MINIMAL
    )
    writer.writeheader()
    writer.writerows(rows)
    return buffer.getvalue()


def dumps(data: dict[str, Any]) -> str:
    return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
