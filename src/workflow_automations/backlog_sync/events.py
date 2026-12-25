"""Stage events for cycle time: ``backlog-sync events`` (BS-023).

See docs/specs/value-stream.md "Stage events" and docs/specs/backlog-sync.md
"Classification gate" (Stage events). The command appends to an internal JSON Lines file
the facts no other source shows:

- **Readiness**, replayed from the open and restricted spec trees commit by commit (first
  parent, oldest first), so an event is dated to the commit that changed it
  (``at_source: commit``). An SRS is ready when its template is a ``ready`` one (claimed,
  or the default when it claims none) and it has no gaps against it; passing an
  ``intake`` template is not ready. An absent file, a stub or a file that does not parse
  gives no event and leaves the last state as it was, so a gate hold never looks like
  lost readiness.
- **Gate holds**, from ``review-queue.tsv`` and the decisions file given to the same
  export. An item in the queue is ``gate_queued``; an item that left it is
  ``gate_decided`` when the decisions file has a decision for it (the gate would have
  queued it ``stale`` otherwise), else ``gate_cleared`` with the digests of the hold it
  ends. Gate files carry no times, so these events use the run's time
  (``at_source: observed``).

Each candidate is compared with the latest event of its group for that uid (readiness
by kind; the gate by kind, both digests, policy version and decision), so a repeated run
adds nothing and a return to an earlier state is recorded. The file never holds a title,
text, alias or matched word, and is written next to the identity registry, never inside
an item tree. It is replaced atomically, so a crash leaves the previous file whole.
"""

from __future__ import annotations

import csv
import json
import os
import subprocess
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from workflow_automations.backlog_sync.execution import tree_root_above
from workflow_automations.backlog_sync.gate import QUEUE_HEADER, Decision
from workflow_automations.backlog_sync.model import load_item
from workflow_automations.backlog_sync.templates import (
    GENERATED_DIRS,
    ITEM_DIRS,
    TEMPLATES,
    default_template,
    gaps,
)

SCHEMA = "workflow-automations/value-stream-events"
VERSION = 1
HEADER = {"schema": SCHEMA, "version": VERSION}
READINESS_KINDS = ("readiness_passed", "readiness_lost")
GATE_KINDS = ("gate_queued", "gate_decided", "gate_cleared")
SRS_TYPE = "Requirement"


class EventsError(ValueError):
    """The events cannot be computed or written; the file is left as it was."""


def _dump(obj: dict[str, Any]) -> str:
    return json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def utc(when: datetime) -> str:
    return when.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


# --- the events file --------------------------------------------------------------------


def read_events(path: Path) -> list[dict[str, Any]]:
    """The events after the header; a missing file has none. Anything else is refused."""
    if not path.exists():
        return []
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        raise EventsError(f"{path}: cannot read: {exc}") from exc
    if not lines:
        raise EventsError(f"{path}: empty; expected the {SCHEMA} header line")
    try:
        header = json.loads(lines[0])
    except json.JSONDecodeError as exc:
        raise EventsError(f"{path}:1: not JSON: {exc}") from exc
    if header != HEADER:
        raise EventsError(f"{path}:1: not a {SCHEMA} version {VERSION} file")
    events = []
    for n, line in enumerate(lines[1:], start=2):
        try:
            event = json.loads(line)
        except json.JSONDecodeError as exc:
            raise EventsError(f"{path}:{n}: not JSON: {exc}") from exc
        if not isinstance(event, dict) or not {"uid", "kind", "at", "evidence"} <= set(event):
            raise EventsError(f"{path}:{n}: not an event")
        events.append(event)
    return events


def append_events(path: Path, new: list[dict[str, Any]]) -> None:
    """Append ``new`` by writing the whole file beside it and renaming it into place."""
    if not new and path.exists():
        return
    old = path.read_bytes() if path.exists() else (_dump(HEADER) + "\n").encode("utf-8")
    data = old + "".join(_dump(e) + "\n" for e in new).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except OSError as exc:
        raise EventsError(f"{path}: not written, the previous file is unchanged: {exc}") from exc
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


def check_out_path(out: Path) -> Path:
    """The physical path of ``out``, refused when it lies inside an item tree."""
    out = out.resolve()
    if out.exists() and not out.is_file():
        raise EventsError(f"{out} exists and is not a file")
    tree = tree_root_above(out.parent)
    if tree is not None:
        raise EventsError(
            f"{out} is inside the item tree {tree}; stage events are internal and go next "
            "to the identity registry, never into a tree"
        )
    return out


# --- readiness --------------------------------------------------------------------------


@dataclass(frozen=True)
class Commit:
    tree: str
    sha: str
    time: int  # committer time, Unix seconds
    order: int  # position in its tree's first-parent history


def _git(repo: Path, *args: str) -> bytes:
    try:
        done = subprocess.run(
            ["git", "-C", str(repo), *args], capture_output=True, check=True, timeout=600
        )
    except FileNotFoundError as exc:
        raise EventsError("git is not installed") from exc
    except subprocess.CalledProcessError as exc:
        err = exc.stderr.decode("utf-8", "replace").strip()
        raise EventsError(f"git {' '.join(args[:2])} in {repo}: {err}") from exc
    return done.stdout


@dataclass
class Tree:
    """A spec tree (open or restricted) somewhere in a git work tree."""

    name: str
    repo: Path  # the repository's top level
    prefix: str  # the tree root inside it, "" for the top level

    @classmethod
    def at(cls, name: str, path: Path) -> Tree:
        path = path.resolve()
        if not path.is_dir():
            raise EventsError(f"--{name} {path}: not a directory")
        top = Path(_git(path, "rev-parse", "--show-toplevel").decode().strip()).resolve()
        prefix = path.relative_to(top).as_posix()
        return cls(name, top, "" if prefix == "." else prefix)

    def rel(self, repo_path: str) -> str | None:
        """The path inside the tree, or None when it is outside it or not an item file."""
        if self.prefix:
            if not repo_path.startswith(self.prefix + "/"):
                return None
            repo_path = repo_path[len(self.prefix) + 1 :]
        if not repo_path.endswith(".md") or repo_path.split("/")[0] not in ITEM_DIRS:
            return None
        if any(repo_path.startswith(g + "/") for g in GENERATED_DIRS):
            return None
        return repo_path

    def commits(self) -> list[Commit]:
        args = ["log", "--first-parent", "--reverse", "--format=%H %P%x09%ct", "HEAD"]
        if self.prefix:
            args += ["--", self.prefix]
        out = []
        for n, line in enumerate(_git(self.repo, *args).decode().splitlines()):
            shas, ct = line.split("\t")
            out.append(Commit(self.name, shas.split()[0], int(ct), n))
        return out

    def changes(self, sha: str) -> list[tuple[str, str]]:
        """(status, repo path) of the item files a commit changes against its first parent."""
        parents = _git(self.repo, "rev-list", "--parents", "-n", "1", sha).decode().split()
        base = ["--root", sha] if len(parents) == 1 else [parents[1], sha]
        args = ["diff-tree", "-r", "-z", "--no-renames", "--name-status", "--no-commit-id"]
        args += base
        if self.prefix:
            args += ["--", self.prefix]
        parts = _git(self.repo, *args).decode("utf-8").split("\0")
        pairs = [(parts[i], parts[i + 1]) for i in range(0, len(parts) - 1, 2)]
        return [(status, path) for status, path in pairs if self.rel(path) is not None]

    def blob(self, sha: str, repo_path: str) -> bytes:
        return _git(self.repo, "show", f"{sha}:{repo_path}")


def _state(path: Path, root: Path, rel: str) -> tuple[str, str, str] | None:
    """(uid, ready or lost, template) for a full SRS file; None for anything else."""
    item, _ = load_item(path, root)
    if item is None or item.is_stub or item.type != SRS_TYPE or not item.uid:
        return None
    claim = item.meta.get("template")
    template = TEMPLATES.get(claim) if isinstance(claim, str) else None
    if claim is None:
        template = default_template(item.type)
    name = template.name if template is not None else str(claim)
    ready = template is not None and template.maturity == "ready" and not gaps(item, rel)
    return item.uid, "readiness_passed" if ready else "readiness_lost", name


def readiness_history(trees: list[Tree]) -> dict[str, list[dict[str, Any]]]:
    """Per uid, the readiness changes replayed over every commit of every tree."""
    commits = [c for t in trees for c in t.commits()]
    commits.sort(key=lambda c: (c.time, [t.name for t in trees].index(c.tree), c.order))
    by_name = {t.name: t for t in trees}
    history: dict[str, list[dict[str, Any]]] = {}
    last: dict[str, str] = {}
    with tempfile.TemporaryDirectory(prefix="bs-events-") as scratch:
        roots = {t.name: Path(scratch) / t.name for t in trees}
        for commit in commits:
            tree = by_name[commit.tree]
            root = roots[tree.name]
            for status, repo_path in tree.changes(commit.sha):
                rel = tree.rel(repo_path)
                assert rel is not None
                target = root / rel
                if status.startswith("D"):
                    target.unlink(missing_ok=True)  # absent: no event, state kept
                    continue
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(tree.blob(commit.sha, repo_path))
                state = _state(target, root, rel)
                if state is None:
                    continue  # a stub, another type, or unparsed: no event
                uid, kind, template = state
                # An SRS starts not ready: only passing gives a first event.
                if last.get(uid, "readiness_lost") == kind:
                    continue
                last[uid] = kind
                history.setdefault(uid, []).append(
                    {
                        "uid": uid,
                        "kind": kind,
                        "at": utc(datetime.fromtimestamp(commit.time, UTC)),
                        "at_source": "commit",
                        "evidence": {
                            "template": template,
                            "tree": tree.name,
                            "commit": commit.sha,
                        },
                    }
                )
    return history


def readiness_events(
    history: dict[str, list[dict[str, Any]]], existing: list[dict[str, Any]]
) -> list[dict[str, Any]]:
    """The replayed changes not yet in the file, after each uid's latest recorded one."""
    latest: dict[str, dict[str, Any]] = {}
    for event in existing:
        if event["kind"] in READINESS_KINDS:
            latest[event["uid"]] = event
    new: list[dict[str, Any]] = []
    for uid, changes in history.items():
        seen = latest.get(uid)
        if seen is None:
            new.extend(changes)
            continue
        commits = [c["evidence"]["commit"] for c in changes]
        at = seen.get("evidence", {}).get("commit")
        if at in commits:
            new.extend(changes[commits.index(at) + 1 :])
        elif changes[-1]["kind"] != seen["kind"]:
            new.append(changes[-1])  # history was rewritten: record only where it is now
    return sorted(new, key=lambda e: (e["at"], e["uid"]))


# --- gate holds -------------------------------------------------------------------------


@dataclass(frozen=True)
class Hold:
    uid: str
    fields_sha256: str
    inputs_sha256: str
    policy_version: str


def read_queue(path: Path) -> dict[str, Hold]:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise EventsError(f"{path}: cannot read: {exc}") from exc
    rows = list(csv.reader(text.splitlines(), delimiter="\t", quoting=csv.QUOTE_NONE))
    if not rows or tuple(rows[0]) != QUEUE_HEADER:
        raise EventsError(f"{path}: not a review-queue.tsv (header {', '.join(QUEUE_HEADER)})")
    holds: dict[str, Hold] = {}
    for n, row in enumerate(rows[1:], start=2):
        if len(row) != len(QUEUE_HEADER):
            raise EventsError(f"{path}:{n}: expected {len(QUEUE_HEADER)} columns")
        values = dict(zip(QUEUE_HEADER, row, strict=True))
        holds[values["uid"]] = Hold(
            values["uid"],
            values["fields_sha256"],
            values["inputs_sha256"],
            values["policy_version"],
        )
    return holds


def _gate_key(event: dict[str, Any]) -> tuple[str, ...]:
    ev = event.get("evidence", {})
    return (
        event["kind"],
        str(ev.get("fields_sha256")),
        str(ev.get("inputs_sha256")),
        str(ev.get("policy_version")),
        str(ev.get("decision", "")),
    )


def gate_events(
    queue: dict[str, Hold],
    decisions: dict[str, Decision],
    existing: list[dict[str, Any]],
    at: str,
) -> list[dict[str, Any]]:
    latest: dict[str, dict[str, Any]] = {}
    for event in existing:
        if event["kind"] in GATE_KINDS:
            latest[event["uid"]] = event

    def event(uid: str, kind: str, evidence: dict[str, str]) -> dict[str, Any]:
        return {"uid": uid, "kind": kind, "at": at, "at_source": "observed", "evidence": evidence}

    candidates: list[dict[str, Any]] = []
    for uid in sorted(set(queue) | set(latest)):
        hold = queue.get(uid)
        if hold is not None:
            candidates.append(
                event(
                    uid,
                    "gate_queued",
                    {
                        "policy_version": hold.policy_version,
                        "fields_sha256": hold.fields_sha256,
                        "inputs_sha256": hold.inputs_sha256,
                    },
                )
            )
            continue
        seen = latest[uid]
        if seen["kind"] != "gate_queued":
            continue  # not held, and no hold to end
        decision = decisions.get(uid)
        if decision is not None:
            candidates.append(
                event(
                    uid,
                    "gate_decided",
                    {
                        "policy_version": decision.policy_version,
                        "fields_sha256": decision.fields_sha256,
                        "inputs_sha256": decision.inputs_sha256,
                        "decision": decision.decision,
                    },
                )
            )
        else:
            ended = seen["evidence"]
            candidates.append(
                event(
                    uid,
                    "gate_cleared",
                    {k: ended[k] for k in ("policy_version", "fields_sha256", "inputs_sha256")},
                )
            )
    return [
        c
        for c in candidates
        if c["uid"] not in latest or _gate_key(c) != _gate_key(latest[c["uid"]])
    ]


# --- the command ------------------------------------------------------------------------


@dataclass
class Result:
    added: list[dict[str, Any]]
    total: int


def run_events(
    out: Path,
    trees: list[tuple[str, Path]],
    queue: Path | None,
    decisions: Path | None,
    at: datetime,
) -> Result:
    """Compute every candidate, then append the new events in one atomic write."""
    from workflow_automations.backlog_sync.gate import GateError, load_decisions

    out = check_out_path(out)
    existing = read_events(out)
    new = readiness_events(readiness_history([Tree.at(n, p) for n, p in trees]), existing)
    if queue is not None:
        try:
            given = load_decisions(decisions) if decisions is not None else {}
        except GateError as exc:
            raise EventsError(str(exc)) from exc
        new += gate_events(read_queue(queue), given, existing, utc(at))
    elif decisions is not None:
        raise EventsError("--decisions goes with --queue, the review queue of the same export")
    append_events(out, new)
    return Result(new, len(existing) + len(new))


def parse_time(text: str) -> datetime:
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise EventsError(f"--at {text!r}: not an ISO 8601 time") from exc
    if when.tzinfo is None:
        raise EventsError(f"--at {text!r}: give a time zone, for example 2026-12-25T10:00:00Z")
    return when


__all__ = [
    "EventsError",
    "GATE_KINDS",
    "HEADER",
    "READINESS_KINDS",
    "SCHEMA",
    "append_events",
    "gate_events",
    "parse_time",
    "read_events",
    "read_queue",
    "readiness_events",
    "readiness_history",
    "run_events",
]
