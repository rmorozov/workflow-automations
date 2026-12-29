"""Submit-time graph validation on the candidate tree (BS-013).

docs/specs/backlog-sync.md, "Item files", submit-time validation and paired transitions.

Two changes can each pass alone and break the graph together, and the open and restricted
trees live in two repositories joined by stubs and private coverage. So a submit is
checked on the **candidate**: the pair of revisions the private active manifest names,
the coverage generation it names, and the change applied to its repository the way the
submit queue will apply it (a cherry-pick onto the tip, computed with
``git merge-tree --merge-base``, without a work tree). The whole ``check --combined``
rule set runs on the result.

A candidate carries an open change, a restricted change, a new coverage file, or any
combination. When it brings no coverage file, the candidate coverage is the base
generation's file with the change's own delta applied: a full item the change adds gets
an ``exported`` row, an edge it adds a ``written`` row, and rows of full items and
written edges it removes are dropped. Every other disposition change (a new stub, a
reclassification) needs an explicit coverage file, so the paired change and its coverage
are validated as one.

The result records the base (manifest serial, open revision, restricted revision,
generation), the changes, and the candidate trees. It is stale as soon as the active
manifest moves. ``land`` re-validates a fresh, clean result, writes the new revisions and
generation first and advances the manifest by compare-and-swap last; a crash before that
swap leaves only revisions and generations no manifest names, which ``recover`` discards.
"""

from __future__ import annotations

import contextlib
import csv
import io
import json
import os
import shutil
import subprocess
import tempfile
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath

from workflow_automations.backlog_sync.check import (
    ITEM_DIRS,
    _canonical_edge_key,
    _edge_key,
    _Graph,
    check_combined,
    load_tree,
)
from workflow_automations.backlog_sync.manifest import (
    BINDINGS_NAME,
    CasConflict,
    Manifest,
    ManifestError,
    advance,
    digest,
    generation_coverage,
    generation_dir,
    generation_file,
    init_state,
    manifests,
    read_active,
    unnamed_generations,
    write_generation,
)
from workflow_automations.backlog_sync.model import (
    PROVISIONAL_PREFIX,
    Finding,
    valid_number,
    valid_uid,
)

RESULT_FORMAT = "backlog-sync-candidate/1"
REVISION_REFS = "refs/backlog-sync/revisions/"
CANDIDATE_COVERAGE = "coverage.tsv (candidate)"
_GIT_IDENTITY = {
    "GIT_AUTHOR_NAME": "backlog-sync",
    "GIT_AUTHOR_EMAIL": "backlog-sync@localhost",
    "GIT_COMMITTER_NAME": "backlog-sync",
    "GIT_COMMITTER_EMAIL": "backlog-sync@localhost",
}


class GitError(Exception):
    """A git command failed or a revision does not name what it must."""


class LandError(Exception):
    """A result cannot be landed: it has findings or no longer reproduces."""


class StaleResult(LandError):
    """The active manifest moved since the result was computed."""

    def __init__(self, reasons: list[str]) -> None:
        super().__init__("; ".join(reasons))
        self.reasons = reasons


# --- git ---------------------------------------------------------------------------


def _git(repo: Path, *args: str, stdin: bytes | None = None, ok: tuple[int, ...] = (0,)):
    env = dict(os.environ, **_GIT_IDENTITY, GIT_TERMINAL_PROMPT="0")
    proc = subprocess.run(
        ["git", "-C", str(repo), "-c", "core.fsync=committed", *args],
        input=stdin,
        capture_output=True,
        env=env,
        check=False,
    )
    if proc.returncode not in ok:
        message = proc.stderr.decode("utf-8", "replace").strip() or f"exit {proc.returncode}"
        raise GitError(f"git {' '.join(args[:2])} in {repo}: {message}")
    return proc


def resolve_commit(repo: Path, rev: str) -> str:
    """The full commit id ``rev`` names in ``repo``."""
    if not rev or rev.startswith("-"):
        raise GitError(f"{rev!r} is not a revision")
    proc = _git(repo, "rev-parse", "--verify", "--quiet", f"{rev}^{{commit}}", ok=(0, 1))
    if proc.returncode != 0:
        raise GitError(f"{rev} is not a commit in {repo}")
    return proc.stdout.decode().strip()


def _tree_of(repo: Path, commit: str) -> str:
    return _git(repo, "rev-parse", f"{commit}^{{tree}}").stdout.decode().strip()


def apply_change(repo: Path, tip: str, change: str) -> tuple[str | None, list[str]]:
    """Cherry-pick ``change`` onto ``tip`` in memory: (tree id, []) or (None, conflicts)."""
    parents = _git(repo, "rev-list", "--parents", "-n", "1", change).stdout.decode().split()
    if len(parents) != 2:
        raise GitError(f"change {change[:12]} must be one commit with exactly one parent")
    proc = _git(
        repo,
        "merge-tree",
        "--write-tree",
        "--name-only",
        "--no-messages",
        f"--merge-base={parents[1]}",
        tip,
        change,
        ok=(0, 1),
    )
    lines = proc.stdout.decode("utf-8", "replace").splitlines()
    if proc.returncode == 0:
        return lines[0], []
    conflicts = [line for line in lines[1:] if line]
    return None, conflicts or ["(unknown)"]


def materialize(repo: Path, tree: str, dest: Path) -> None:
    """Write the item directories (``spec/``, ``test-cases/``) of ``tree`` under ``dest``.

    ``dest`` must be absent or empty: writing over an older tree would leave files the
    new tree removed, so a reader would see content that is no longer there.
    """
    if dest.exists() and (not dest.is_dir() or any(dest.iterdir())):
        raise GitError(f"{dest} is not empty; a tree is written only into a fresh directory")
    dest.mkdir(parents=True, exist_ok=True)
    listing = _git(repo, "ls-tree", "-r", "-z", "--full-tree", tree, "--", *ITEM_DIRS)
    entries: list[tuple[str, str]] = []
    for record in listing.stdout.split(b"\0"):
        if not record:
            continue
        meta, raw_path = record.split(b"\t", 1)
        mode, kind, oid = meta.decode().split()
        path = raw_path.decode("utf-8", "surrogateescape")
        parts = PurePosixPath(path).parts
        if kind != "blob" or mode not in ("100644", "100755"):
            continue  # symlinks and submodules are not item files
        if not parts or parts[0] not in ITEM_DIRS or any(p in ("", ".", "..") for p in parts):
            continue
        entries.append((oid, path))
    if not entries:
        return
    batch = _git(repo, "cat-file", "--batch", stdin="".join(f"{o}\n" for o, _ in entries).encode())
    data, offset = batch.stdout, 0
    for oid, path in entries:
        end = data.index(b"\n", offset)
        header = data[offset:end].decode().split()
        if header[0] != oid or header[1] != "blob":
            raise GitError(f"cat-file returned {header} for {oid}")
        size = int(header[2])
        body = data[end + 1 : end + 1 + size]
        offset = end + 1 + size + 1
        target = dest.joinpath(*PurePosixPath(path).parts)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(body)


def _write_revision(repo: Path, tree: str, parent: str, message: str) -> str:
    """Commit ``tree`` on ``parent`` and keep it reachable under a revision ref."""
    commit = _git(repo, "commit-tree", tree, "-p", parent, stdin=message.encode()).stdout
    sha = commit.decode().strip()
    _git(repo, "update-ref", f"{REVISION_REFS}{sha}", sha)
    return sha


def _revision_refs(repo: Path) -> dict[str, str]:
    out = _git(repo, "for-each-ref", "--format=%(refname) %(objectname)", REVISION_REFS)
    refs: dict[str, str] = {}
    for line in out.stdout.decode().splitlines():
        name, sha = line.split()
        refs[name] = sha
    return refs


# --- candidate coverage ---------------------------------------------------------------


def _snapshot(open_root: Path, restricted_root: Path) -> tuple[dict[str, str], set[str]]:
    """Item dispositions by uid and edge keys of a pair, built as ``check --combined`` does."""
    open_tree = load_tree(open_root, "open")
    restricted = load_tree(restricted_root, "restricted")
    items: dict[str, str] = {}
    nodes = {}
    for tree in (open_tree, restricted):
        for uid, item in tree.items.items():
            if not item.is_stub and uid not in nodes:
                nodes[uid] = (tree.name, item)
                items[uid] = "exported"
    for tree in (open_tree, restricted):
        for uid, item in tree.items.items():
            if item.is_stub and uid not in items:
                items[uid] = item.stub or ""
                if item.stub == "reference":
                    nodes[uid] = (tree.name, item)
    return items, {_edge_key(edge) for edge in _Graph(nodes).edges}


def derive_coverage(
    base: tuple[Path, Path], candidate: tuple[Path, Path], base_coverage: bytes
) -> bytes:
    """The base coverage with the candidate change's item and edge delta applied."""
    try:
        rows = list(
            csv.reader(
                io.StringIO(base_coverage.decode("utf-8"), newline=""), delimiter="\t", strict=True
            )
        )
    except (UnicodeDecodeError, csv.Error):
        return base_coverage  # check_combined reports the broken file itself
    if not rows:
        return base_coverage
    base_items, base_edges = _snapshot(*base)
    cand_items, cand_edges = _snapshot(*candidate)
    removed_items = {u for u, d in base_items.items() if d == "exported" and u not in cand_items}
    removed_edges = base_edges - cand_edges

    def edge_key(raw: str) -> str | None:
        return _canonical_edge_key(raw) if raw.count(":") == 2 else None

    kept: list[list[str]] = [rows[0]]
    present_items: set[str] = set()
    present_edges: set[str] = set()
    for row in rows[1:]:
        if len(row) >= 3:
            record, key, disposition = row[0].strip(), row[1].strip(), row[2].strip()
            if record == "item":
                if key in removed_items and disposition == "exported":
                    continue
                present_items.add(key)
            elif record == "edge" and (canonical := edge_key(key)) is not None:
                if canonical in removed_edges and disposition == "written":
                    continue
                present_edges.add(canonical)
        kept.append(row)
    added_items = [
        u
        for u, d in sorted(cand_items.items())
        if d == "exported" and u not in base_items and u not in present_items
    ]
    added_edges = sorted(k for k in cand_edges - base_edges if k not in present_edges)
    if len(kept) == len(rows) and not added_items and not added_edges:
        return base_coverage
    kept.extend(["item", u, "exported", "added by the candidate change"] for u in added_items)
    kept.extend(["edge", k, "written", "added by the candidate change"] for k in added_edges)
    out = io.StringIO()
    csv.writer(out, delimiter="\t", lineterminator="\n").writerows(kept)
    return out.getvalue().encode("utf-8")


def _handles(pair: tuple[Path, Path]) -> list[tuple[str, str, str]]:
    """(file, uid, number) of every item and stub in both trees of a pair."""
    found: list[tuple[str, str, str]] = []
    for root, name in zip(pair, ("open", "restricted"), strict=True):
        for item in load_tree(root, name).items.values():
            found.append((f"{name}/{item.rel}", item.uid, item.number))
    return found


BINDINGS_HEADER = "number\tuid\n"


def generation_bindings(state: Path, generation: int) -> set[tuple[str, str]]:
    """The bindings of a generation; fail closed when its ``bindings.tsv`` is missing.

    The live pair cannot reconstruct retired bindings, so a missing file is never read as
    "no history". ``backlog-sync manifest rebuild-bindings`` rebuilds it from every
    generation's file and every pair a manifest names.
    """
    data = generation_file(state, generation, BINDINGS_NAME)
    if data is None:
        raise ManifestError(
            f"generation {generation} in {state} has no {BINDINGS_NAME}; restore it from "
            "backup or run `backlog-sync manifest rebuild-bindings` before checking or "
            "landing anything"
        )
    return read_bindings(data)


def read_bindings(data: bytes) -> set[tuple[str, str]]:
    """Every (number, uid) binding a ``bindings.tsv`` records."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ManifestError(f"{BINDINGS_NAME} is not UTF-8") from exc
    lines = text.splitlines()
    if not lines or lines[0] + "\n" != BINDINGS_HEADER:
        raise ManifestError(f"{BINDINGS_NAME} must start with the header number, uid")
    found: set[tuple[str, str]] = set()
    for number, line in enumerate(lines[1:], start=2):
        parts = line.split("\t")
        if len(parts) != 2 or not valid_uid(parts[1]) or not valid_number(parts[0], parts[1]):
            raise ManifestError(f"{BINDINGS_NAME}:{number}: malformed binding {line!r}")
        found.add((parts[0], parts[1]))
    return found


def write_bindings(bindings: set[tuple[str, str]]) -> bytes:
    rows = "".join(f"{number}\t{uid}\n" for number, uid in sorted(bindings))
    return (BINDINGS_HEADER + rows).encode("utf-8")


def pair_bindings(pair: tuple[Path, Path]) -> set[tuple[str, str]]:
    return {(number, uid) for _, uid, number in _handles(pair)}


def identity_findings(known: set[tuple[str, str]], candidate: tuple[Path, Path]) -> list[Finding]:
    """A candidate keeps every handle-to-uid binding ever recorded, whatever coverage says.

    ``known`` is the base generation's retired and live bindings plus the base pair's.
    A number once bound to a uid stays bound to it, even after its item was deleted, so
    a recreated FEAT-A must reuse the original uid. A uid keeps its readable number; only
    a provisional ``NEW-<uid>`` may become a readable number, once. Moving a file keeps
    both and passes. Deleting an item is not a finding here.
    """
    by_number: dict[str, set[str]] = defaultdict(set)
    readable: dict[str, set[str]] = defaultdict(set)
    for number, uid in known:
        by_number[number].add(uid)
        if not number.startswith(PROVISIONAL_PREFIX):
            readable[uid].add(number)
    findings: list[Finding] = []
    for where, uid, number in _handles(candidate):
        others = sorted(by_number.get(number, set()) - {uid})
        if others:
            findings.append(
                Finding(
                    where,
                    "identity",
                    f"number {number} is bound to uid {others[0]}; the candidate gives it "
                    f"uid {uid}",
                )
            )
        numbers = readable.get(uid, set())
        if numbers and number not in numbers:
            findings.append(
                Finding(
                    where,
                    "identity",
                    f"uid {uid} is number {', '.join(sorted(numbers))}; the candidate "
                    f"renumbers it {number}",
                )
            )
    return list(dict.fromkeys(findings))


# --- the candidate check ------------------------------------------------------------


@dataclass
class CandidateResult:
    """What a candidate check validated, bound to the manifest it read."""

    serial: int
    open: str
    restricted: str
    generation: int
    open_change: str | None
    restricted_change: str | None
    coverage_file: str | None
    coverage_file_sha256: str | None
    open_tree: str | None
    restricted_tree: str | None
    coverage_sha256: str | None
    findings: list[Finding] = field(default_factory=list)
    bindings_sha256: str | None = None

    @property
    def clean(self) -> bool:
        return not self.findings

    def stale_reasons(self, active: Manifest) -> list[str]:
        """Why this result no longer describes what the queue would produce, or []."""
        reasons: list[str] = []
        if self.open != active.open:
            reasons.append(f"open tip moved from {self.open[:12]} to {active.open[:12]}")
        if self.restricted != active.restricted:
            reasons.append(
                f"restricted tip moved from {self.restricted[:12]} to {active.restricted[:12]}"
            )
        if self.generation != active.generation:
            reasons.append(f"generation moved from {self.generation} to {active.generation}")
        if not reasons and self.serial != active.serial:
            reasons.append(f"manifest moved from serial {self.serial} to {active.serial}")
        return reasons

    def to_json(self) -> str:
        data = {
            "format": RESULT_FORMAT,
            "base": {
                "serial": self.serial,
                "open": self.open,
                "restricted": self.restricted,
                "generation": self.generation,
            },
            "changes": {
                "open": self.open_change,
                "restricted": self.restricted_change,
                "coverage_file": self.coverage_file,
                "coverage_file_sha256": self.coverage_file_sha256,
            },
            "candidate": {
                "open_tree": self.open_tree,
                "restricted_tree": self.restricted_tree,
                "coverage_sha256": self.coverage_sha256,
                "bindings_sha256": self.bindings_sha256,
            },
            "findings": [[f.path, f.rule, f.detail] for f in self.findings],
            "clean": self.clean,
        }
        return json.dumps(data, indent=2) + "\n"

    @classmethod
    def from_json(cls, text: str) -> CandidateResult:
        try:
            data = json.loads(text)
            if data.get("format") != RESULT_FORMAT:
                raise ValueError(f"format is not {RESULT_FORMAT}")
            base, changes, cand = data["base"], data["changes"], data["candidate"]
            return cls(
                serial=base["serial"],
                open=base["open"],
                restricted=base["restricted"],
                generation=base["generation"],
                open_change=changes["open"],
                restricted_change=changes["restricted"],
                coverage_file=changes["coverage_file"],
                coverage_file_sha256=changes["coverage_file_sha256"],
                open_tree=cand["open_tree"],
                restricted_tree=cand["restricted_tree"],
                coverage_sha256=cand["coverage_sha256"],
                bindings_sha256=cand["bindings_sha256"],
                findings=[Finding(*f) for f in data["findings"]],
            )
        except (ValueError, KeyError, TypeError) as exc:
            raise LandError(f"not a candidate result: {exc}") from exc


def check_candidate(
    state: Path,
    open_repo: Path,
    restricted_repo: Path,
    *,
    open_change: str | None = None,
    restricted_change: str | None = None,
    coverage: Path | None = None,
    open_tip: str | None = None,
    restricted_tip: str | None = None,
    generation: int | None = None,
) -> tuple[CandidateResult, bytes, bytes]:
    """Validate the candidate; return the result, its coverage and its bindings bytes.

    ``open_tip``, ``restricted_tip`` and ``generation`` default to the active manifest.
    When given and different from it, the result carries a ``stale`` finding: it was
    computed on a base the queue would not use.
    """
    if open_change is None and restricted_change is None and coverage is None:
        raise ValueError("a candidate needs an open change, a restricted change or coverage")
    active = read_active(state)
    base_open = resolve_commit(open_repo, open_tip or active.open)
    base_restricted = resolve_commit(restricted_repo, restricted_tip or active.restricted)
    base_generation = active.generation if generation is None else generation
    base_coverage = generation_coverage(state, base_generation).read_bytes()
    findings: list[Finding] = []
    result = CandidateResult(
        serial=active.serial,
        open=base_open,
        restricted=base_restricted,
        generation=base_generation,
        open_change=resolve_commit(open_repo, open_change) if open_change else None,
        restricted_change=(
            resolve_commit(restricted_repo, restricted_change) if restricted_change else None
        ),
        coverage_file=str(coverage.resolve()) if coverage is not None else None,
        coverage_file_sha256=None,
        open_tree=None,
        restricted_tree=None,
        coverage_sha256=None,
        findings=findings,
    )
    for reason in result.stale_reasons(active):
        findings.append(Finding("manifest", "stale", f"{reason} (active serial {active.serial})"))

    trees: dict[str, str | None] = {}
    for name, repo, tip, change in (
        ("open", open_repo, base_open, result.open_change),
        ("restricted", restricted_repo, base_restricted, result.restricted_change),
    ):
        if change is None:
            trees[name] = _tree_of(repo, tip)
            continue
        tree, conflicts = apply_change(repo, tip, change)
        trees[name] = tree
        if tree is None:
            findings.append(
                Finding(
                    f"{name}-change",
                    "change",
                    f"{change[:12]} does not apply on the {name} tip {tip[:12]}: "
                    f"conflicts in {', '.join(conflicts)}",
                )
            )
    result.open_tree, result.restricted_tree = trees["open"], trees["restricted"]
    if result.open_tree is None or result.restricted_tree is None:
        return result, b"", b""

    with tempfile.TemporaryDirectory(prefix="backlog-sync-candidate-") as tmp:
        work = Path(tmp)
        cand = (work / "candidate" / "open", work / "candidate" / "restricted")
        materialize(open_repo, result.open_tree, cand[0])
        materialize(restricted_repo, result.restricted_tree, cand[1])
        base = (work / "base" / "open", work / "base" / "restricted")
        materialize(open_repo, _tree_of(open_repo, base_open), base[0])
        materialize(restricted_repo, _tree_of(restricted_repo, base_restricted), base[1])
        known = generation_bindings(state, base_generation)
        known |= pair_bindings(base)
        findings.extend(identity_findings(known, cand))
        candidate_bindings = write_bindings(known | pair_bindings(cand))
        result.bindings_sha256 = digest(candidate_bindings)
        if coverage is not None:
            try:
                candidate_coverage = coverage.read_bytes()
            except OSError as exc:
                raise ManifestError(f"cannot read {coverage}: {exc}") from exc
            result.coverage_file_sha256 = digest(candidate_coverage)
        else:
            candidate_coverage = derive_coverage(base, cand, base_coverage)
        result.coverage_sha256 = digest(candidate_coverage)
        coverage_path = work / "coverage.tsv"
        coverage_path.write_bytes(candidate_coverage)
        for found in check_combined(cand[0], cand[1], coverage_path):
            path = found.path
            if path == str(coverage_path) or path.startswith(f"{coverage_path}:"):
                path = CANDIDATE_COVERAGE + path[len(str(coverage_path)) :]
            findings.append(Finding(path, found.rule, found.detail))
    return result, candidate_coverage, candidate_bindings


# --- landing, reading and recovery -----------------------------------------------------


def land(state: Path, open_repo: Path, restricted_repo: Path, result: CandidateResult) -> Manifest:
    """Promote a clean, fresh result: revisions and generation first, manifest swap last."""
    if not result.clean:
        raise LandError(f"the result has {len(result.findings)} finding(s)")
    active = read_active(state)
    reasons = result.stale_reasons(active)
    if reasons:
        raise StaleResult(reasons)
    coverage = Path(result.coverage_file) if result.coverage_file else None
    redo, candidate_coverage, candidate_bindings = check_candidate(
        state,
        open_repo,
        restricted_repo,
        open_change=result.open_change,
        restricted_change=result.restricted_change,
        coverage=coverage,
        open_tip=result.open,
        restricted_tip=result.restricted,
        generation=result.generation,
    )
    same = (
        redo.open_tree,
        redo.restricted_tree,
        redo.coverage_sha256,
        redo.bindings_sha256,
    ) == (
        result.open_tree,
        result.restricted_tree,
        result.coverage_sha256,
        result.bindings_sha256,
    )
    if redo.findings or not same:
        raise LandError("the candidate no longer reproduces the result; check it again")

    base_coverage = generation_coverage(state, active.generation).read_bytes()
    new_generation: int | None = None
    try:
        generation = active.generation
        base_bindings = generation_file(state, active.generation, BINDINGS_NAME)
        if candidate_coverage != base_coverage or candidate_bindings != base_bindings:
            new_generation = write_generation(
                state,
                candidate_coverage,
                active.generation,
                files={BINDINGS_NAME: candidate_bindings},
            )
            generation = new_generation
        message = f"backlog-sync: manifest serial {active.serial + 1}\n\n"
        open_rev = active.open
        if result.open_change is not None:
            assert result.open_tree is not None
            open_rev = _write_revision(
                open_repo, result.open_tree, active.open, f"{message}Change: {result.open_change}\n"
            )
        restricted_rev = active.restricted
        if result.restricted_change is not None:
            assert result.restricted_tree is not None
            restricted_rev = _write_revision(
                restricted_repo,
                result.restricted_tree,
                active.restricted,
                f"{message}Change: {result.restricted_change}\n",
            )
        return advance(state, active, open_rev, restricted_rev, generation)
    except CasConflict as exc:
        recover(state, open_repo, restricted_repo)  # drops only what no manifest names
        raise StaleResult([str(exc)]) from exc


def init(
    state: Path,
    open_repo: Path,
    open_rev: str,
    restricted_repo: Path,
    restricted_rev: str,
    coverage,
) -> Manifest:
    """Start a state directory at a known pair of revisions and a coverage file."""
    open_sha = resolve_commit(open_repo, open_rev)
    restricted_sha = resolve_commit(restricted_repo, restricted_rev)
    for repo, sha in ((open_repo, open_sha), (restricted_repo, restricted_sha)):
        _git(repo, "update-ref", f"{REVISION_REFS}{sha}", sha)
    with tempfile.TemporaryDirectory(prefix="backlog-sync-init-") as tmp:
        pair = (Path(tmp) / "open", Path(tmp) / "restricted")
        materialize(open_repo, _tree_of(open_repo, open_sha), pair[0])
        materialize(restricted_repo, _tree_of(restricted_repo, restricted_sha), pair[1])
        bindings = write_bindings(pair_bindings(pair))
    return init_state(state, open_sha, restricted_sha, coverage, files={BINDINGS_NAME: bindings})


def _lock(path: Path, mode: int) -> int:
    import fcntl

    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, mode)
    except BaseException:
        os.close(fd)
        raise
    return fd


def _snapshot_serial(dest: Path) -> tuple[Path, int] | None:
    """The snapshot directory ``dest`` links to and its manifest serial, or None."""
    prefix = f".{dest.name}.snap-"
    if not dest.is_symlink():
        return None
    target = Path(os.readlink(dest))
    serial_text = target.name[len(prefix) :].split("-", 1)[0]
    if (
        target.parent != Path(".")
        or not target.name.startswith(prefix)
        or not serial_text.isdigit()
    ):
        raise ManifestError(f"{dest} is a symlink this tool did not make")
    return dest.parent / target.name, int(serial_text)


def read_active_pair(state: Path, open_repo: Path, restricted_repo: Path, dest: Path) -> Manifest:
    """Refresh the consumer view ``dest`` to the active manifest's trees and coverage.

    The complete snapshot is built in a fresh private directory beside ``dest`` and then
    switched in by atomically replacing the symlink ``dest``; nothing a newer manifest
    removed survives. ``dest`` must be absent, an empty directory, or a symlink an earlier
    call made.

    Two locks beside ``dest``: ``.<dest>.refresh`` serializes refreshers from before the
    manifest is read until the switch, so a slow reader of an older manifest never
    republishes withdrawn content, and the switch never replaces a newer serial;
    ``.<dest>.lock`` is taken exclusively only for the switch and the deletion of the
    replaced snapshot, so it waits for every :func:`pinned_view` still reading it.
    """
    import fcntl

    parent = dest.parent
    parent.mkdir(parents=True, exist_ok=True)
    refresh_fd = _lock(parent / f".{dest.name}.refresh", fcntl.LOCK_EX)
    try:
        active = read_active(state)
        current = _snapshot_serial(dest)
        if current is None and dest.exists():
            if not dest.is_dir() or any(dest.iterdir()):
                raise ManifestError(
                    f"{dest} exists and is not a snapshot link or an empty directory"
                )
            dest.rmdir()
        if current is not None and current[1] > active.serial:
            raise ManifestError(
                f"{dest} shows manifest serial {current[1]}, newer than the active {active.serial}"
            )
        snapshot = Path(tempfile.mkdtemp(prefix=f".{dest.name}.snap-{active.serial}-", dir=parent))
        link = parent / f".{dest.name}.link-{snapshot.name.rsplit('-', 1)[-1]}"
        switched = False
        try:
            materialize(open_repo, _tree_of(open_repo, active.open), snapshot / "open")
            materialize(
                restricted_repo,
                _tree_of(restricted_repo, active.restricted),
                snapshot / "restricted",
            )
            shutil.copyfile(
                generation_coverage(state, active.generation), snapshot / "coverage.tsv"
            )
            os.symlink(snapshot.name, link)
            view_fd = _lock(parent / f".{dest.name}.lock", fcntl.LOCK_EX)
            try:
                os.replace(link, dest)
                switched = True
                with contextlib.suppress(OSError):
                    fd = os.open(parent, os.O_RDONLY)
                    os.fsync(fd)
                    os.close(fd)
                if current is not None and current[0] != snapshot:
                    shutil.rmtree(current[0], ignore_errors=True)
            finally:
                os.close(view_fd)
        except BaseException:
            if not switched:
                shutil.rmtree(snapshot, ignore_errors=True)
                with contextlib.suppress(FileNotFoundError):
                    os.unlink(link)
            raise
        return active
    finally:
        os.close(refresh_fd)


@dataclass(frozen=True)
class PinnedView:
    """One consumer snapshot, kept in place until the :func:`pinned_view` block ends."""

    root: Path
    serial: int

    @property
    def open(self) -> Path:
        return self.root / "open"

    @property
    def restricted(self) -> Path:
        return self.root / "restricted"

    @property
    def coverage(self) -> Path:
        return self.root / "coverage.tsv"


@contextlib.contextmanager
def pinned_view(dest: Path):
    """Read one generation of ``dest`` consistently: open tree, restricted tree, coverage.

    Holds a shared lock on ``.<dest>.lock`` while it resolves the link once and for the
    whole block, so a refresh cannot switch or delete that snapshot until the block ends.
    Read through the yielded paths, never through ``dest`` itself.
    """
    import fcntl

    fd = _lock(dest.parent / f".{dest.name}.lock", fcntl.LOCK_SH)
    try:
        current = _snapshot_serial(dest)
        if current is None:
            raise ManifestError(f"{dest} is not a consumer view; refresh it first")
        yield PinnedView(current[0], current[1])
    finally:
        os.close(fd)


def rebuild_bindings(state: Path, open_repo: Path, restricted_repo: Path) -> Manifest:
    """Rebuild ``bindings.tsv`` from every generation's file and every manifest's pair.

    Writes a new generation (the active coverage plus the rebuilt bindings) and advances
    the manifest to it. Every revision a manifest names is kept reachable, so retired
    bindings are recovered from the pairs that still held them. A number found with two
    uids is an error for a person to resolve.
    """
    entries = manifests(state)
    active = entries[-1]
    known: set[tuple[str, str]] = set()
    root = generation_dir(state, active.generation).parent
    for folder in sorted(root.iterdir()):
        data = (
            generation_file(state, int(folder.name), BINDINGS_NAME)
            if folder.name.isdigit()
            else None
        )
        if data is not None:
            known |= read_bindings(data)
    with tempfile.TemporaryDirectory(prefix="backlog-sync-rebuild-") as tmp:
        for entry in entries:
            pair = (Path(tmp) / str(entry.serial) / "open", Path(tmp) / str(entry.serial) / "r")
            materialize(open_repo, _tree_of(open_repo, entry.open), pair[0])
            materialize(restricted_repo, _tree_of(restricted_repo, entry.restricted), pair[1])
            known |= pair_bindings(pair)
    by_number: dict[str, set[str]] = defaultdict(set)
    for number, uid in known:
        by_number[number].add(uid)
    conflicts = sorted(n for n, uids in by_number.items() if len(uids) > 1)
    if conflicts:
        raise ManifestError(f"numbers bound to more than one uid: {', '.join(conflicts)}")
    coverage = generation_coverage(state, active.generation).read_bytes()
    generation = write_generation(
        state, coverage, active.generation, files={BINDINGS_NAME: write_bindings(known)}
    )
    return advance(state, active, active.open, active.restricted, generation)


def recover(state: Path, open_repo: Path, restricted_repo: Path) -> list[str]:
    """Discard revisions and generations that no manifest names. Run inside the queue."""
    entries = manifests(state)
    actions: list[str] = []
    for name, repo, named in (
        ("open", open_repo, {m.open for m in entries}),
        ("restricted", restricted_repo, {m.restricted for m in entries}),
    ):
        for ref, sha in sorted(_revision_refs(repo).items()):
            if sha not in named:
                _git(repo, "update-ref", "-d", ref, sha)
                actions.append(f"{name}: discarded unnamed revision {sha}")
    for folder in unnamed_generations(state):
        shutil.rmtree(folder)
        actions.append(f"discarded unnamed generation {folder.name}")
    return actions


# --- command line ---------------------------------------------------------------------

EXIT_OK, EXIT_FINDINGS = 0, 1


def run_check(parser, args) -> int:
    """``backlog-sync check --candidate``."""
    import sys

    missing = [f for f in ("state", "open_repo", "restricted_repo") if getattr(args, f) is None]
    if missing:
        parser.error("--candidate needs --state, --open-repo and --restricted-repo")
    if args.open_change is None and args.restricted_change is None and args.coverage is None:
        parser.error("--candidate needs --open-change, --restricted-change or --coverage")
    try:
        result, _, _ = check_candidate(
            args.state,
            args.open_repo,
            args.restricted_repo,
            open_change=args.open_change,
            restricted_change=args.restricted_change,
            coverage=args.coverage,
            open_tip=args.open_tip,
            restricted_tip=args.restricted_tip,
            generation=args.generation,
        )
    except (GitError, ManifestError) as exc:
        parser.error(str(exc))
    if args.result is not None:
        args.result.write_text(result.to_json(), encoding="utf-8")
    for finding in result.findings:
        print(finding, file=sys.stdout)
    count = len(result.findings)
    print(f"{count} finding{'s' if count != 1 else ''}", file=sys.stderr)
    return EXIT_FINDINGS if result.findings else EXIT_OK


def run_queue(parser, args) -> int:
    """``backlog-sync land`` and ``backlog-sync manifest init|show|recover``."""
    import sys

    try:
        if args.command == "land":
            try:
                text = args.result.read_text(encoding="utf-8")
            except OSError as exc:
                parser.error(f"cannot read {args.result}: {exc}")
            try:
                new = land(
                    args.state,
                    args.open_repo,
                    args.restricted_repo,
                    CandidateResult.from_json(text),
                )
            except StaleResult as exc:
                for reason in exc.reasons:
                    print(f"manifest: stale: {reason}", file=sys.stdout)
                return EXIT_FINDINGS
            except LandError as exc:
                print(f"{args.result}: land: {exc}", file=sys.stdout)
                return EXIT_FINDINGS
            print(new.to_json(), end="")
            return EXIT_OK
        if args.action == "init":
            try:
                coverage = args.coverage.read_bytes()
            except OSError as exc:
                parser.error(f"cannot read {args.coverage}: {exc}")
            first = init(
                args.state,
                args.open_repo,
                args.open_rev,
                args.restricted_repo,
                args.restricted_rev,
                coverage,
            )
            print(first.to_json(), end="")
        elif args.action == "show":
            print(read_active(args.state).to_json(), end="")
        elif args.action == "rebuild-bindings":
            print(
                rebuild_bindings(args.state, args.open_repo, args.restricted_repo).to_json(), end=""
            )
        else:
            for action in recover(args.state, args.open_repo, args.restricted_repo):
                print(action)
    except (GitError, ManifestError) as exc:
        parser.error(str(exc))
    return EXIT_OK
