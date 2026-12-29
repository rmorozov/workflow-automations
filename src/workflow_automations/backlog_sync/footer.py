"""Commit footer checker: `TFS:`, `Spec-Change:` and `Compat:` trailers.

Rules (docs/specs/backlog-sync.md#commit-footers):

1. At least one `TFS:` reference, each work item named once, every ID existing and
   not Removed. Errors.
2. Release attribution is advice: the item's own iteration when it is in the release
   hierarchy, otherwise its nearest ancestor's, walking parents up to the SRS
   (Requirement); sprint iterations are ignored. On a release-line branch
   (`<product>/<major>.x`) a different major gives one review comment per item.
3. `Compat:` is `additive` or `breaking`; `breaking` on a release-line branch is an
   error. `Spec-Change:` names one change reference.

The trailer grammar is `ado_common.trailers`, shared with cycle-time. The checker
reads the commit message and, for rules 1 and 2, one or more
`ado_common.snapshot` files. It never writes to ADO and never changes work item state.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterable, Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from workflow_automations.ado_common.relations import HIERARCHY_REVERSE
from workflow_automations.ado_common.snapshot import RawSnapshot, load_snapshot
from workflow_automations.ado_common.trailers import SPEC_ITEM, parse_trailers
from workflow_automations.ado_common.workitem import relation_target_id, safe_int

ERROR = "error"
ADVICE = "advice"

REQUIREMENT = "Requirement"
REMOVED = "Removed"

_RELEASE_BRANCH = re.compile(r"^(?:refs/heads/)?(?P<product>[^/]+)/(?P<major>\d+)\.x$")
_VERSION_LEAF = re.compile(r"^v?(?P<major>\d+)(?:\.(?:\d+|x))*$", re.IGNORECASE)


@dataclass(frozen=True)
class Comment:
    """One verdict line: an error blocks (exit 1), advice only comments."""

    severity: str
    rule: str
    message: str
    ids: tuple[int, ...] = ()

    def __str__(self) -> str:
        return f"{self.severity}: [{self.rule}] {self.message}"

    def to_json(self) -> dict[str, Any]:
        data = asdict(self)
        data["ids"] = list(self.ids)
        return data


@dataclass
class Footers:
    """The parsed trailer block of one commit message."""

    tfs: list[int] = field(default_factory=list)  # in order, duplicates kept
    spec_changes: list[str] = field(default_factory=list)
    compat: list[str] = field(default_factory=list)
    problems: list[Comment] = field(default_factory=list)


# ---------------------------------------------------------------- message parsing


def parse_footers(text: str, comment_char: str = "#") -> Footers:
    """The `TFS:`, `Compat:` and `Spec-Change:` footers, by the shared trailer grammar.

    `ado_common.trailers` does the parsing; each of its problems becomes a
    `malformed` error. `Spec-Item:` trailers and problems are not this check's.
    """
    trailers = parse_trailers(text, comment_char)
    return Footers(
        tfs=trailers.tfs,
        spec_changes=trailers.spec_changes,
        compat=trailers.compat,
        problems=[
            Comment(ERROR, "malformed", problem.message)
            for problem in trailers.problems
            if problem.footer != SPEC_ITEM
        ],
    )


# ---------------------------------------------------------------- work item lookup

# The fields this check reads; records that disagree on any of them conflict.
_USED_FIELDS = ("System.WorkItemType", "System.State", "System.IterationPath", "parent")


class CollectionError(ValueError):
    """Snapshots that cannot be combined (different collections)."""


@dataclass(frozen=True)
class WorkItem:
    id: int
    type: str
    state: str | None  # None when the record has no System.State
    iteration: str
    parent: int | None
    rev: int


class Snapshots:
    """Work items from one or more snapshots of one ADO collection.

    The highest `System.Rev` wins whatever the input order. Records at that
    revision that disagree on a field this check reads are a conflict: the ID is
    listed in `conflicts` and never treated as verified. `linked` and `omitted` IDs
    are known to exist but their state is not, so they cannot be verified either.
    """

    def __init__(self, snapshots: Iterable[RawSnapshot]) -> None:
        self.items: dict[int, WorkItem] = {}
        self.conflicts: dict[int, list[str]] = {}
        self.partial: set[int] = set()
        self.omitted: set[int] = set()
        snapshots = list(snapshots)
        _check_collection(snapshots)
        best: dict[int, list[tuple[WorkItem, tuple[Any, ...]]]] = {}
        for snapshot in snapshots:
            for raw in snapshot.items:
                item = _work_item(raw)
                used = (item.type, item.state, item.iteration, item.parent)
                known = best.get(item.id)
                if known is None or item.rev > known[0][0].rev:
                    best[item.id] = [(item, used)]
                elif item.rev == known[0][0].rev:
                    known.append((item, used))
            self.partial.update(snapshot.linked)
            self.omitted.update(snapshot.omitted)
        for wi_id, records in best.items():
            differing = [
                name
                for position, name in enumerate(_USED_FIELDS)
                if len({used[position] for _, used in records}) > 1
            ]
            if differing:
                self.conflicts[wi_id] = differing
            else:
                self.items[wi_id] = records[0][0]

    @classmethod
    def load(cls, paths: Iterable[Path]) -> Snapshots:
        return cls(load_snapshot(path) for path in paths)


def _collection(snapshot: RawSnapshot) -> str:
    return snapshot.source.get("base_url", "").strip().rstrip("/").lower()


def _check_collection(snapshots: Sequence[RawSnapshot]) -> None:
    """Numeric IDs are unique per collection only: refuse to mix collections."""
    if len(snapshots) < 2:
        return
    collections = [_collection(s) for s in snapshots]
    if "" in collections:
        raise CollectionError(
            "a snapshot has no source.base_url; cannot tell whether the snapshots "
            "come from one ADO collection"
        )
    if len(set(collections)) > 1:
        raise CollectionError(
            "snapshots come from different ADO collections: " + ", ".join(sorted(set(collections)))
        )


def _work_item(raw: dict[str, Any]) -> WorkItem:
    fields = raw.get("fields", {})
    parent = safe_int(fields.get("System.Parent"))
    if parent is None:
        for relation in raw.get("relations", []):
            if relation.get("rel") == HIERARCHY_REVERSE:
                parent = relation_target_id(relation.get("url"))
                break
    state = fields.get("System.State")
    return WorkItem(
        id=raw["id"],
        type=str(fields.get("System.WorkItemType", "")),
        state=state if isinstance(state, str) and state else None,
        iteration=str(fields.get("System.IterationPath", "")),
        parent=parent,
        rev=safe_int(fields.get("System.Rev")) or 0,
    )


# ---------------------------------------------------------------- release attribution


def _segments(path: str) -> list[str]:
    return [part.lower() for part in path.replace("/", "\\").split("\\") if part]


def is_release_iteration(path: str, release_roots: Sequence[str]) -> bool:
    """True when `path` is strictly below one of the release hierarchy roots."""
    segments = _segments(path)
    for root in release_roots:
        prefix = _segments(root)
        if prefix and len(segments) > len(prefix) and segments[: len(prefix)] == prefix:
            return True
    return False


def release_major(path: str) -> str | None:
    """The major version of a release iteration leaf: `...\\5.x` and `...\\5.3` give 5."""
    leaf = path.replace("/", "\\").rstrip("\\").rsplit("\\", 1)[-1]
    match = _VERSION_LEAF.match(leaf)
    return str(int(match.group("major"))) if match else None


def release_line(branch: str) -> tuple[str, str] | None:
    """`os-a/6.x` gives ("os-a", "6"); trunk and other branches give None."""
    match = _RELEASE_BRANCH.match(branch)
    return (match.group("product"), str(int(match.group("major")))) if match else None


@dataclass(frozen=True)
class Attribution:
    item: WorkItem | None  # the item whose iteration decided, None if none did
    reason: str = ""  # why no attribution, when item is None


def attribute(wi_id: int, lookup: Snapshots, release_roots: Sequence[str]) -> Attribution:
    """Own release iteration, else the nearest ancestor's, up to and including the SRS."""
    seen: set[int] = set()
    current = lookup.items.get(wi_id)
    while current is not None:
        if current.id in seen:
            return Attribution(None, f"parent cycle at #{current.id}")
        seen.add(current.id)
        if is_release_iteration(current.iteration, release_roots):
            return Attribution(current)
        if current.type == REQUIREMENT:
            return Attribution(None, f"no release iteration up to SRS #{current.id}")
        if current.parent is None:
            return Attribution(
                None, f"no release iteration up to #{current.id}, which has no parent"
            )
        parent = lookup.items.get(current.parent)
        if current.parent in lookup.conflicts:
            return Attribution(
                None, f"snapshots disagree on parent #{current.parent} of #{current.id}"
            )
        if parent is None:
            return Attribution(
                None, f"parent #{current.parent} of #{current.id} is not in the snapshot"
            )
        current = parent
    return Attribution(None, "not in the snapshot")


# ---------------------------------------------------------------- the check


@dataclass
class Options:
    lookup: Snapshots | None = None
    release_roots: Sequence[str] = ()
    branch: str | None = None
    comment_char: str = "#"


def check_message(text: str, options: Options) -> list[Comment]:
    footers = parse_footers(text, options.comment_char)
    comments = list(footers.problems)

    if not footers.tfs and not any(c.rule == "malformed" for c in footers.problems):
        comments.append(Comment(ERROR, "missing", "no 'TFS: #<id>' trailer"))
    elif not footers.tfs:
        comments.append(Comment(ERROR, "missing", "no well-formed 'TFS: #<id>' trailer"))

    unique: list[int] = []
    for wi_id in footers.tfs:
        if wi_id not in unique:
            unique.append(wi_id)
    for wi_id in unique:
        count = footers.tfs.count(wi_id)
        if count > 1:
            comments.append(
                Comment(ERROR, "duplicate", f"#{wi_id} is named {count} times", (wi_id,))
            )

    line = release_line(options.branch) if options.branch else None
    if line is not None and "breaking" in footers.compat:
        comments.append(
            Comment(
                ERROR,
                "compat",
                f"'Compat: breaking' is rejected on release line {options.branch}",
            )
        )
    if len(footers.compat) > 1:
        comments.append(Comment(ERROR, "compat", "more than one 'Compat:' trailer"))

    if options.lookup is not None:
        comments.extend(_check_items(unique, options, line))
    return comments


def _check_items(
    ids: Sequence[int], options: Options, line: tuple[str, str] | None
) -> list[Comment]:
    lookup = options.lookup
    assert lookup is not None
    comments: list[Comment] = []
    for wi_id in ids:
        item = lookup.items.get(wi_id)
        if wi_id in lookup.conflicts:
            fields = ", ".join(lookup.conflicts[wi_id])
            comments.append(
                Comment(
                    ERROR,
                    "conflict",
                    f"#{wi_id}: snapshots hold different records at its highest revision "
                    f"({fields} differ); refresh the snapshot",
                    (wi_id,),
                )
            )
            continue
        if item is None:
            if wi_id in lookup.omitted:
                why = "was not returned by ADO when the snapshot was taken (no access or deleted)"
            elif wi_id in lookup.partial:
                why = "is only a linked label in the snapshot; its state is unknown"
            else:
                why = "is not in the snapshot"
            comments.append(Comment(ERROR, "unknown", f"#{wi_id} {why}", (wi_id,)))
            continue
        if item.state is None:
            comments.append(
                Comment(
                    ERROR,
                    "unknown",
                    f"#{wi_id}: the snapshot record has no System.State; cannot verify it "
                    "is not Removed",
                    (wi_id,),
                )
            )
            continue
        if item.state == REMOVED:
            comments.append(
                Comment(ERROR, "removed", f"#{wi_id} ({item.type}) is Removed", (wi_id,))
            )
            continue
        if line is None or not options.release_roots:
            continue
        found = attribute(wi_id, lookup, options.release_roots)
        if found.item is None:
            comments.append(
                Comment(
                    ADVICE,
                    "release",
                    f"#{wi_id} has no release attribution ({found.reason})",
                    (wi_id,),
                )
            )
            continue
        major = release_major(found.item.iteration)
        via = "" if found.item.id == wi_id else f", via {found.item.type} #{found.item.id}"
        if major is None:
            comments.append(
                Comment(
                    ADVICE,
                    "release",
                    f"#{wi_id}: cannot read a release version from iteration "
                    f"{found.item.iteration!r}{via}",
                    (wi_id,),
                )
            )
        elif major != line[1]:
            comments.append(
                Comment(
                    ADVICE,
                    "release",
                    f"#{wi_id} ({item.type}) is attributed to release {major} (iteration "
                    f"{found.item.iteration!r}{via}), but branch {options.branch} is "
                    f"release line {line[1]}",
                    (wi_id,),
                )
            )
    return comments


def has_errors(comments: Iterable[Comment]) -> bool:
    return any(comment.severity == ERROR for comment in comments)


def render(comments: Sequence[Comment], fmt: str) -> str:
    if fmt == "json":
        return json.dumps([c.to_json() for c in comments], indent=2) + "\n"
    return "".join(f"{comment}\n" for comment in comments)
