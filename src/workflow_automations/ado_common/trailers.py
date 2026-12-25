"""Commit trailer grammar shared by backlog-sync and cycle-time.

Reads the trailer block of a commit message the way `git interpret-trailers --parse`
does and returns the footers the value-stream tools use
(docs/specs/backlog-sync.md#commit-footers, docs/specs/value-stream.md#coupling-contract):

```text
tfs-trailer       = "TFS:" SP wi-ref *("," SP wi-ref) LF   ; link only
wi-ref            = "#" 1*DIGIT                            ; ADO work item ID
spec-trailer      = "Spec-Change:" SP change-ref LF
compat-trailer    = "Compat:" SP ("additive" / "breaking") LF
spec-item-trailer = "Spec-Item:" SP uid LF                 ; SRS with no ADO ID yet
```

Parsing only: no work item lookup and no policy. A footer-shaped line that the
block does not accept, or one off the grammar, is a `TrailerProblem`; each problem
names the footer it concerns so a caller can ignore footers it does not use.
Standard library only; nothing here imports a tool package.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field

TFS = "TFS"
COMPAT = "Compat"
SPEC_CHANGE = "Spec-Change"
SPEC_ITEM = "Spec-Item"

# Git's trailer line: a token of letters, digits and dashes, optional spaces, a colon.
_TRAILER = re.compile(r"^(?P<key>[A-Za-z0-9][A-Za-z0-9-]*)\s*:(?P<sep>\s?)(?P<value>.*)$")
# Lines that try to be one of our footers, well-formed or not ("TFS #1", "tfs:#1",
# "Compat breaking", "Spec-Change I0a1", "Spec-Item 0190..."), but not prose that
# starts with the word ("TFS migration notes", "Compat breaking changes are listed below").
_SHAPES = (
    (TFS, re.compile(r"^\s*tfs\s*(?:[:#]|\d)", re.IGNORECASE)),
    (COMPAT, re.compile(r"^\s*compat(?:ibility)?\s*(?::.*|\s+\S+)$", re.IGNORECASE)),
    (SPEC_CHANGE, re.compile(r"^\s*spec[-_ ]?change\s*(?::.*|\s+\S+)$", re.IGNORECASE)),
    (SPEC_ITEM, re.compile(r"^\s*spec[-_ ]?items?\s*(?::.*|\s+\S+)$", re.IGNORECASE)),
)
_KEYS = {name.lower(): name for name, _ in _SHAPES}
# Trailers git itself writes; with one present a quarter of trailer lines suffices.
_GIT_GENERATED = ("Signed-off-by: ", "(cherry picked from commit ")
_TFS_VALUE = re.compile(r"^#(\d+)(?:, #(\d+))*$")
_WI_REF = re.compile(r"#(\d+)")
_COMPAT_VALUES = ("additive", "breaking")
_CHANGE_REF = re.compile(r"^\S+$")
_PATCH_DIVIDER = re.compile(r"^---(?:\s|$)")
_SCISSORS = re.compile(r"^# -+ >8 -+$")


@dataclass(frozen=True)
class TrailerProblem:
    """A footer-shaped line that is not a well-formed trailer, or not in the block."""

    footer: str  # TFS, Compat, Spec-Change or Spec-Item
    line: int  # 1-based, in the message after comment lines are dropped
    detail: str

    @property
    def message(self) -> str:
        return f"line {self.line}: {self.detail}"


@dataclass
class Trailers:
    """The footers of one commit message, in message order, duplicates kept."""

    tfs: list[int] = field(default_factory=list)
    spec_changes: list[str] = field(default_factory=list)
    compat: list[str] = field(default_factory=list)
    spec_items: list[str] = field(default_factory=list)
    problems: list[TrailerProblem] = field(default_factory=list)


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


def valid_uid(value: str) -> bool:
    """A UUIDv7 in canonical lowercase form, as backlog-sync mints them."""
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return False
    return str(parsed) == value and parsed.version == 7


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


def parse_trailers(text: str, comment_char: str = "#") -> Trailers:
    """Parse the trailer block of a message the way `git interpret-trailers` does.

    The block is the last paragraph after the subject when git's rule accepts it
    (`_block_verdict`). A footer-shaped line anywhere else, or one off the grammar
    inside the block, is a problem, so a misplaced or mistyped declaration never
    passes as absent.
    """
    result = Trailers()
    lines = message_lines(text, comment_char)
    # Git ends the log message at the first patch divider ("---" then whitespace or
    # end of line, trailer.c find_patch_start); nothing below it is a trailer.
    divider = next((i for i, line in enumerate(lines) if _PATCH_DIVIDER.match(line)), None)
    if divider is not None:
        for number, line in enumerate(lines[divider + 1 :], start=divider + 2):
            name = _shaped(line)
            if name is not None:
                result.problems.append(
                    TrailerProblem(
                        name,
                        number,
                        f"{name} line {line.strip()!r} is below git's patch "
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
            result.problems.append(
                TrailerProblem(name, number, f"{name} line {line.strip()!r} {where}")
            )

    previous_key: str | None = None
    item_taken = False  # the trailer above added a Spec-Item uid
    for number, line in block:
        if line[:1] in " \t":
            if previous_key in _KEYS and previous_key != SPEC_ITEM.lower():
                result.problems.append(
                    TrailerProblem(
                        _KEYS[previous_key],
                        number,
                        f"continuation of a {previous_key} trailer; write the value on one line",
                    )
                )
                if _shaped(line) == SPEC_ITEM:
                    # Git folds it into the value above; file it under Spec-Item too,
                    # so a caller reading only Spec-Item sees the lost uid.
                    result.problems.append(
                        TrailerProblem(
                            SPEC_ITEM,
                            number,
                            f"{SPEC_ITEM} line {line.strip()!r} is indented, so git reads it "
                            "as a continuation of the trailer above; remove the leading "
                            "whitespace",
                        )
                    )
                continue
            if previous_key == SPEC_ITEM.lower():
                # Git reads the continuation as part of the value, so the uid as
                # written is not what git sees: take it back. Reported apart from the
                # check below, so a caller that ignores Spec-Item still sees an
                # indented footer under it.
                if item_taken:
                    result.spec_items.pop()
                    item_taken = False
                result.problems.append(
                    TrailerProblem(
                        SPEC_ITEM,
                        number,
                        f"continuation of a {previous_key} trailer; write the value on one line",
                    )
                )
            if (name := _shaped(line)) is not None:
                # Git folds an indented line into the trailer above it, so an
                # indented footer would silently become part of e.g. Change-Id.
                result.problems.append(
                    TrailerProblem(
                        name,
                        number,
                        f"{name} line {line.strip()!r} is indented, so git "
                        "reads it as a continuation of the trailer above; remove the "
                        "leading whitespace",
                    )
                )
            continue
        match = _TRAILER.match(line)
        key = match.group("key").lower() if match else None
        previous_key = key
        item_taken = False
        name = _shaped(line)
        footer = _KEYS.get(key) if key is not None else name
        if footer == TFS:
            _parse_tfs(number, line, match, result)
        elif footer == COMPAT:
            _parse_compat(number, line, match, result)
        elif footer == SPEC_CHANGE:
            _parse_spec_change(number, line, match, result)
        elif footer == SPEC_ITEM:
            before = len(result.spec_items)
            _parse_spec_item(number, line, match, result)
            item_taken = len(result.spec_items) > before
            continue
        elif name is not None:
            # A trailer git reads under another key, e.g. "Spec_Change: x".
            result.problems.append(_malformed(name, number, line, f"a well-formed {name} trailer"))
    return result


def _exact(match: re.Match[str] | None, key: str) -> bool:
    """`Key: value` with no space before the colon and exactly one after it."""
    if match is None:
        return False
    raw_key = match.string[: match.start("sep")]
    return raw_key.lower() == f"{key.lower()}:" and match.group("sep") == " "


def _malformed(footer: str, number: int, line: str, expected: str) -> TrailerProblem:
    return TrailerProblem(footer, number, f"{line.strip()!r} is not {expected}")


def _parse_tfs(number: int, line: str, match: re.Match[str] | None, result: Trailers) -> None:
    expected = "'TFS: #<id>' or 'TFS: #<id>, #<id>'"
    if not _exact(match, TFS) or match is None or not _TFS_VALUE.match(match.group("value")):
        result.problems.append(_malformed(TFS, number, line, expected))
        return
    result.tfs.extend(int(ref) for ref in _WI_REF.findall(match.group("value")))


def _parse_compat(number: int, line: str, match: re.Match[str] | None, result: Trailers) -> None:
    expected = "'Compat: additive' or 'Compat: breaking'"
    if not _exact(match, COMPAT) or match is None or match.group("value") not in _COMPAT_VALUES:
        result.problems.append(_malformed(COMPAT, number, line, expected))
        return
    result.compat.append(match.group("value"))


def _parse_spec_change(
    number: int, line: str, match: re.Match[str] | None, result: Trailers
) -> None:
    expected = "'Spec-Change: <change-ref>' (one reference, no spaces)"
    if (
        not _exact(match, SPEC_CHANGE)
        or match is None
        or not _CHANGE_REF.match(match.group("value"))
    ):
        result.problems.append(_malformed(SPEC_CHANGE, number, line, expected))
        return
    result.spec_changes.append(match.group("value"))


def _parse_spec_item(number: int, line: str, match: re.Match[str] | None, result: Trailers) -> None:
    expected = "'Spec-Item: <uid>' (one UUIDv7, canonical lowercase)"
    if not _exact(match, SPEC_ITEM) or match is None or not valid_uid(match.group("value")):
        result.problems.append(_malformed(SPEC_ITEM, number, line, expected))
        return
    result.spec_items.append(match.group("value"))
