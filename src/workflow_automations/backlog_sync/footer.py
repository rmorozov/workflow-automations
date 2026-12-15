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
_TFS_LIKE = re.compile(r"^\s*tfs\s*(?:[:#]|\d)", re.IGNORECASE)
_TFS_VALUE = re.compile(r"^#(\d+)(?:, #(\d+))*$")
_WI_REF = re.compile(r"#(\d+)")
_COMPAT_VALUES = ("additive", "breaking")
_CHANGE_REF = re.compile(r"^\S+$")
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


def _is_trailer_block(paragraph: Sequence[tuple[int, str]]) -> bool:
    """Git's rule: at least a quarter of the lines are trailers (continuations count)."""
    trailers = sum(1 for _, line in paragraph if _TRAILER.match(line) or (line[:1] in " \t"))
    return trailers > 0 and trailers * 4 >= len(paragraph)


def parse_footers(text: str, comment_char: str = "#") -> Footers:
    """Parse the trailer block (the last paragraph after the subject) of a message.

    `TFS:`-like lines anywhere else, or malformed ones inside the block, are
    reported as malformed so a typo never passes as a missing footer.
    """
    footers = Footers()
    paragraphs = _paragraphs(message_lines(text, comment_char))
    block: list[tuple[int, str]] = []
    if len(paragraphs) > 1 and _is_trailer_block(paragraphs[-1]):
        block = paragraphs[-1]
    in_block = {number for number, _ in block}

    for paragraph in paragraphs:
        for number, line in paragraph:
            if number in in_block or not _TFS_LIKE.match(line):
                continue
            footers.problems.append(
                Comment(
                    ERROR,
                    "malformed",
                    f"line {number}: {line.strip()!r} is outside the trailer block; "
                    "git trailers are the last paragraph, after a blank line",
                )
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
            continue
        match = _TRAILER.match(line)
        key = match.group("key").lower() if match else None
        previous_key = key
        if key == "tfs" or (key is None and _TFS_LIKE.match(line)):
            _parse_tfs(number, line, match, footers)
        elif key == "compat":
            _parse_compat(number, line, match, footers)
        elif key == "spec-change":
            _parse_spec_change(number, line, match, footers)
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


@dataclass(frozen=True)
class WorkItem:
    id: int
    type: str
    state: str
    iteration: str
    parent: int | None
    rev: int


class Snapshots:
    """Work items from one or more snapshots; the highest `System.Rev` wins.

    `linked` and `omitted` IDs are known to exist but their state is not, so they
    cannot be verified as not Removed.
    """

    def __init__(self, snapshots: Iterable[RawSnapshot]) -> None:
        self.items: dict[int, WorkItem] = {}
        self.partial: set[int] = set()
        self.omitted: set[int] = set()
        for snapshot in snapshots:
            for raw in snapshot.items:
                item = _work_item(raw)
                known = self.items.get(item.id)
                if known is None or item.rev > known.rev:
                    self.items[item.id] = item
            self.partial.update(snapshot.linked)
            self.omitted.update(snapshot.omitted)

    @classmethod
    def load(cls, paths: Iterable[Path]) -> Snapshots:
        return cls(load_snapshot(path) for path in paths)


def _work_item(raw: dict[str, Any]) -> WorkItem:
    fields = raw.get("fields", {})
    parent = safe_int(fields.get("System.Parent"))
    if parent is None:
        for relation in raw.get("relations", []):
            if relation.get("rel") == HIERARCHY_REVERSE:
                parent = relation_target_id(relation.get("url"))
                break
    return WorkItem(
        id=raw["id"],
        type=str(fields.get("System.WorkItemType", "")),
        state=str(fields.get("System.State", "")),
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
        if item is None:
            if wi_id in lookup.omitted:
                why = "was not returned by ADO when the snapshot was taken (no access or deleted)"
            elif wi_id in lookup.partial:
                why = "is only a linked label in the snapshot; its state is unknown"
            else:
                why = "is not in the snapshot"
            comments.append(Comment(ERROR, "unknown", f"#{wi_id} {why}", (wi_id,)))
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
