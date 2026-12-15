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

The checker reads the commit message and, for rules 1 and 2, one or more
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
from workflow_automations.ado_common.workitem import relation_target_id, safe_int

ERROR = "error"
ADVICE = "advice"

REQUIREMENT = "Requirement"
REMOVED = "Removed"

# Git's trailer line: a token of letters, digits and dashes, optional spaces, a colon.
_TRAILER = re.compile(r"^(?P<key>[A-Za-z0-9][A-Za-z0-9-]*)\s*:(?P<sep>\s?)(?P<value>.*)$")
# Lines that try to be a TFS trailer, well-formed or not ("TFS #1", "tfs:#1", "TFS : #1").
# Lines that try to be one of our footers, well-formed or not ("TFS #1", "tfs:#1",
# "Compat breaking", "Spec-Change I0a1"), but not prose that starts with the word
# ("TFS migration notes", "Compat breaking changes are listed below").
_SHAPES = (
    ("TFS", re.compile(r"^\s*tfs\s*(?:[:#]|\d)", re.IGNORECASE)),
    ("Compat", re.compile(r"^\s*compat(?:ibility)?\s*(?::.*|\s+\S+)$", re.IGNORECASE)),
    (
        "Spec-Change",
        re.compile(r"^\s*spec[-_ ]?change\s*(?::.*|\s+\S+)$", re.IGNORECASE),
    ),
)
# Trailers git itself writes; with one present a quarter of trailer lines suffices.
_GIT_GENERATED = ("Signed-off-by: ", "(cherry picked from commit ")
_TFS_VALUE = re.compile(r"^#(\d+)(?:, #(\d+))*$")
_WI_REF = re.compile(r"#(\d+)")
_COMPAT_VALUES = ("additive", "breaking")
_CHANGE_REF = re.compile(r"^\S+$")
_PATCH_DIVIDER = re.compile(r"^---(?:\s|$)")
_SCISSORS = re.compile(r"^# -+ >8 -+$")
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


def message_lines(text: str, comment_char: str = "#") -> list[str]:
    """Lines git keeps after `--cleanup=strip`: no comments, nothing below scissors.

    A commit-msg hook may see comment lines (`git commit --cleanup=verbatim` or
    `-v`), so they are dropped here; trailing whitespace is trimmed per line.
    """
    lines: list[str] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if _SCISSORS.match(raw.rstrip()):
            break
        if comment_char and raw.startswith(comment_char):
            continue
        lines.append(raw.rstrip())
    return lines


def _paragraphs(lines: Sequence[str]) -> list[list[tuple[int, str]]]:
    """Non-empty line runs with 1-based line numbers."""
    paragraphs: list[list[tuple[int, str]]] = []
    current: list[tuple[int, str]] = []
    for number, line in enumerate(lines, start=1):
        if line.strip():
            current.append((number, line))
        elif current:
            paragraphs.append(current)
            current = []
    if current:
        paragraphs.append(current)
    return paragraphs


def _block_verdict(paragraph: Sequence[tuple[int, str]]) -> tuple[bool, tuple[int, str] | None]:
    """Git's trailer-block rule (trailer.c), scanning the paragraph backwards.

    The paragraph is a trailer block when every line is a trailer or a continuation
    of one; or when it holds a git-generated trailer (`Signed-off-by: `, `(cherry
    picked from commit `) and trailers are at least a quarter of its lines. Returns
    the verdict and, when it fails, the first line that is not a trailer.
    """
    trailers = non_trailers = continuations = 0
    recognized = False
    first_bad: tuple[int, str] | None = None
    for number, line in reversed(paragraph):
        if line[:1] in " \t":
            continuations += 1
            continue
        if line.startswith(_GIT_GENERATED):
            recognized = True
            trailers += 1 + continuations
        elif _TRAILER.match(line):
            trailers += 1 + continuations
        else:
            non_trailers += 1 + continuations
            first_bad = (number, line)
        continuations = 0
    non_trailers += continuations  # leading whitespace lines continue nothing
    if trailers and not non_trailers:
        return True, None
    if recognized and trailers * 3 >= non_trailers:
        return True, None
    return False, first_bad


def _shaped(line: str) -> str | None:
    """The footer a line is trying to be, well-formed or not; None for prose."""
    for name, pattern in _SHAPES:
        if pattern.match(line):
            return name
    return None


def parse_footers(text: str, comment_char: str = "#") -> Footers:
    """Parse the trailer block of a message the way `git interpret-trailers` does.

    The block is the last paragraph after the subject when git's rule accepts it
    (`_block_verdict`). A footer-shaped line (`TFS`, `Compat`, `Spec-Change`)
    anywhere else, or one off the grammar inside the block, is `malformed`, so a
    misplaced or mistyped declaration never passes as absent.
    """
    footers = Footers()
    lines = message_lines(text, comment_char)
    # Git ends the log message at the first patch divider ("---" then whitespace or
    # end of line, trailer.c find_patch_start); nothing below it is a trailer.
    divider = next((i for i, line in enumerate(lines) if _PATCH_DIVIDER.match(line)), None)
    if divider is not None:
        for number, line in enumerate(lines[divider + 1 :], start=divider + 2):
            name = _shaped(line)
            if name is not None:
                footers.problems.append(
                    Comment(
                        ERROR,
                        "malformed",
                        f"line {number}: {name} line {line.strip()!r} is below git's patch "
                        f"divider on line {divider + 1} ({lines[divider].strip()!r}); git "
                        "reads no trailers there",
                    )
                )
        lines = lines[:divider]
    paragraphs = _paragraphs(lines)
    block: list[tuple[int, str]] = []
    why_not = ""
    if len(paragraphs) > 1:
        accepted, first_bad = _block_verdict(paragraphs[-1])
        if accepted:
            block = paragraphs[-1]
        elif first_bad is not None:
            why_not = (
                f"; git does not read the last paragraph as trailers because line "
                f"{first_bad[0]} ({first_bad[1].strip()!r}) is not a trailer"
            )
    in_block = {number for number, _ in block}

    for index, paragraph in enumerate(paragraphs):
        for number, line in paragraph:
            name = _shaped(line)
            if number in in_block or name is None:
                continue
            if index == len(paragraphs) - 1 and len(paragraphs) > 1:
                where = f"is not a git trailer{why_not}"
            elif index == 0:
                where = "is in the subject paragraph; trailers go in the last paragraph"
            else:
                where = (
                    "is not in the last paragraph; git reads trailers only from the "
                    "last paragraph, after a blank line"
                )
            footers.problems.append(
                Comment(ERROR, "malformed", f"line {number}: {name} line {line.strip()!r} {where}")
            )

    previous_key: str | None = None
    for number, line in block:
        if line[:1] in " \t":
            if previous_key in ("tfs", "compat", "spec-change"):
                footers.problems.append(
                    Comment(
                        ERROR,
                        "malformed",
                        f"line {number}: continuation of a {previous_key} trailer; "
                        "write the value on one line",
                    )
                )
            elif (name := _shaped(line)) is not None:
                # Git folds an indented line into the trailer above it, so an
                # indented footer would silently become part of e.g. Change-Id.
                footers.problems.append(
                    Comment(
                        ERROR,
                        "malformed",
                        f"line {number}: {name} line {line.strip()!r} is indented, so git "
                        "reads it as a continuation of the trailer above; remove the "
                        "leading whitespace",
                    )
                )
            continue
        match = _TRAILER.match(line)
        key = match.group("key").lower() if match else None
        previous_key = key
        name = _shaped(line)
        if key == "tfs" or (key is None and name == "TFS"):
            _parse_tfs(number, line, match, footers)
        elif key == "compat" or (key is None and name == "Compat"):
            _parse_compat(number, line, match, footers)
        elif key == "spec-change" or (key is None and name == "Spec-Change"):
            _parse_spec_change(number, line, match, footers)
        elif name is not None:
            # A trailer git reads under another key, e.g. "Spec_Change: x".
            footers.problems.append(_malformed(number, line, f"a well-formed {name} trailer"))
    return footers


def _exact(match: re.Match[str] | None, key: str) -> bool:
    """`Key: value` with no space before the colon and exactly one after it."""
    if match is None:
        return False
    raw_key = match.string[: match.start("sep")]
    return raw_key.lower() == f"{key.lower()}:" and match.group("sep") == " "


def _malformed(number: int, line: str, expected: str) -> Comment:
    return Comment(ERROR, "malformed", f"line {number}: {line.strip()!r} is not {expected}")


def _parse_tfs(number: int, line: str, match: re.Match[str] | None, footers: Footers) -> None:
    expected = "'TFS: #<id>' or 'TFS: #<id>, #<id>'"
    if not _exact(match, "TFS"):
        footers.problems.append(_malformed(number, line, expected))
        return
    assert match is not None
    value = match.group("value")
    if not _TFS_VALUE.match(value):
        footers.problems.append(_malformed(number, line, expected))
        return
    footers.tfs.extend(int(ref) for ref in _WI_REF.findall(value))


def _parse_compat(number: int, line: str, match: re.Match[str] | None, footers: Footers) -> None:
    expected = "'Compat: additive' or 'Compat: breaking'"
    if not _exact(match, "Compat") or match is None or match.group("value") not in _COMPAT_VALUES:
        footers.problems.append(_malformed(number, line, expected))
        return
    footers.compat.append(match.group("value"))


def _parse_spec_change(
    number: int, line: str, match: re.Match[str] | None, footers: Footers
) -> None:
    expected = "'Spec-Change: <change-ref>' (one reference, no spaces)"
    if (
        not _exact(match, "Spec-Change")
        or match is None
        or not _CHANGE_REF.match(match.group("value"))
    ):
        footers.problems.append(_malformed(number, line, expected))
        return
    footers.spec_changes.append(match.group("value"))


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
