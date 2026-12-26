"""Verify and release tail milestones of one SRS, once per release line (CT-023).

The design is docs/specs/value-stream.md#stages; the output is described in
docs/specs/cycle-time.md#srs-lead-time. This module only decides milestones; ``srs`` cuts
them into stages L6 (verify) and L7 (release tail) after L5.

- **Release lines** come from the containment table that ``cycle-time contain`` writes
  (CT-016): one row per merged change with its line, status and first tag. The SRS's changes
  are the merged changes of the topics of the Tasks linked to it. A line takes the changes
  the table puts on it; a trunk change not tagged yet goes to the next major, written as the
  empty line.
- **L7** ends at the first tag of the line that contains all of the SRS's changes for that
  line. The table gives each change its first tag; tags on one line are taken to contain
  each other in time order, so that tag is the latest of them.
- **L6** ends when the last Bug linked to the SRS and opened before that line's tag is
  Closed, but never after the tag: a Bug not Closed at the tag flags ``open_at_release``.
  Before the line has a tag, every linked Bug opened by ``as_of`` counts.

Assumptions not confirmed with the owner, each kept only here:

- ``RELEASE_CODE_TYPES``: only Task changes decide L7 and ``no_code``. A Bug's fix is not
  waited for, so a Bug open at the tag leaves L7 at the tag and is flagged instead.
- Every Bug linked to the SRS counts on every line: the view does not say which line a Bug
  was found on.
"""

from __future__ import annotations

import csv
import io
from dataclasses import dataclass
from pathlib import Path

from workflow_automations.cycle_time import containment
from workflow_automations.cycle_time.model import Input, InputError, WorkItem, parse_time

# Work item types whose merged changes an SRS must ship (see the module docstring).
RELEASE_CODE_TYPES = ("Task",)

# What a line's L7 is waiting on. ``no_code``: the SRS's Tasks merged nothing, so it has
# only L6, on the empty line.
TAGGED, OPEN, UNKNOWN, NO_CODE = "tagged", "open", "unknown", "no_code"
NOT_IN_TABLE = "not_in_table"  # a merged change the containment table has no row for


class TableError(InputError):
    """The containment table is not one ``cycle-time contain`` wrote."""


@dataclass(frozen=True)
class Row:
    change: int
    line: str
    status: str
    tag_at: int | None
    reason: str


def read_table(path: Path) -> dict[int, Row]:
    """Read ``contain --table`` output; refuse another column set or a bad row.

    Messages name the line and the column, never a cell's value.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise TableError(f"{path}: no such containment table") from exc
    except UnicodeDecodeError as exc:
        raise TableError(f"{path}: not UTF-8") from exc
    reader = csv.DictReader(io.StringIO(text), delimiter="\t")
    header = reader.fieldnames or []
    if tuple(header) != containment.TABLE_COLUMNS:
        raise TableError(
            f"{path.name}: columns must be {', '.join(containment.TABLE_COLUMNS)}, in that order"
        )
    rows: dict[int, Row] = {}
    for raw in reader:
        where = f"{path.name} line {reader.line_num}"
        if None in raw or any(v is None for v in raw.values()):
            raise TableError(f"{where}: cell count differs from the header")
        change = raw["change"]
        if not change.isascii() or not change.isdigit():
            raise TableError(f"{where}: change is not a number")
        if int(change) in rows:
            raise TableError(f"{where}: change repeats")
        status = raw["status"]
        if status not in containment.STATUSES:
            raise TableError(f"{where}: status must be one of {', '.join(containment.STATUSES)}")
        tag_at = None
        if status == "tagged":
            if not raw["line"] or not raw["tag"]:
                raise TableError(f"{where}: a tagged change needs line and tag")
            try:
                tag_at = parse_time(raw["tag_at"], f"{where}: tag_at")
            except InputError as exc:
                raise TableError(f"{where}: tag_at is not a time with a zone") from exc
        elif raw["tag"] or raw["tag_at"]:
            raise TableError(f"{where}: only a tagged change has tag and tag_at")
        # The reason reaches the output as a flag, so only contain's own words pass.
        if status == UNKNOWN and raw["reason"] not in containment.UNKNOWN_REASONS:
            raise TableError(
                f"{where}: reason must be one of {', '.join(containment.UNKNOWN_REASONS)}"
            )
        if status != UNKNOWN and raw["reason"]:
            raise TableError(f"{where}: only an unknown change has a reason")
        if status == "untracked" and raw["line"]:
            raise TableError(f"{where}: an untracked change has no line")
        rows[int(change)] = Row(int(change), raw["line"], status, tag_at, raw["reason"])
    return rows


def merged(data: Input) -> set[int]:
    """Numbers of the changes whose last ending is a merge, as ``contain`` counts them."""
    return {m.number for m in containment.merged_changes(data)}


def srs_changes(data: Input, task_ids: list[int], merged: set[int]) -> set[int]:
    """Merged changes of the code topics of these work items."""
    found: set[int] = set()
    for wi_id in task_ids:
        item = data.work_items.get(wi_id)
        if item is None or item.type not in RELEASE_CODE_TYPES:
            continue
        for topic in data.topics_of(wi_id):
            found.update(c.number for c in topic.changes if c.number in merged)
    return found


@dataclass(frozen=True)
class Bug:
    id: int
    opened: int
    states: tuple[tuple[str, int], ...]  # (state, at), up to the Bug's cutoff

    @classmethod
    def of(cls, item: WorkItem, cutoff: int) -> Bug:
        states = tuple((s.state, s.at) for s in item.states if s.at <= cutoff)
        opened = item.history.created_at if item.history and item.history.created_at else None
        if opened is None:
            opened = item.states[0].at
        return cls(item.id, opened, states)

    def closed_at(self, at: int) -> int | None:
        """When the Bug was last Closed, if it is Closed at ``at``; else None."""
        before = [(s, t) for s, t in self.states if t <= at]
        if not before or before[-1][0] != "Closed":
            return None
        since = before[-1][1]
        for state, t in reversed(before):
            if state != "Closed":
                break
            since = t
        return since


@dataclass(frozen=True)
class Verified:
    bugs: tuple[int, ...]  # Bugs that count on this line
    open: tuple[int, ...]  # of them, those not Closed at the cap
    last_closed: int | None  # last close among them, None when none counts or one is open


def verify(bugs: list[Bug], cap: int | None, as_of: int) -> Verified:
    """Bugs opened before ``cap`` (the line's tag; by ``as_of`` when there is none yet)."""
    relevant = sorted(
        (b for b in bugs if (b.opened < cap if cap is not None else b.opened <= as_of)),
        key=lambda b: b.id,
    )
    at = cap if cap is not None else as_of
    closes = {b.id: b.closed_at(at) for b in relevant}
    still_open = tuple(i for i, c in closes.items() if c is None)
    done = [c for c in closes.values() if c is not None]
    last = None if still_open or not done else max(done)
    return Verified(tuple(b.id for b in relevant), still_open, last)


@dataclass(frozen=True)
class LineTail:
    """One release line of an SRS: its L7 state and the Bugs that decide L6."""

    line: str  # "" for the next major from trunk, or when no line is known
    status: str  # tagged, open, unknown or no_code
    tag_at: int | None  # tagged only
    changes: tuple[int, ...]
    reasons: tuple[str, ...]  # why containment is unknown (the table's reason column)
    untracked: tuple[int, ...]  # the SRS's changes on a branch that is no release path
    verified: Verified


def tails(changes: set[int], table: dict[int, Row], bugs: list[Bug], as_of: int) -> list[LineTail]:
    """Group the SRS's merged changes by release line and decide each line's milestones.

    Within a line, a change not tagged yet keeps L7 open; else a change of unknown
    containment makes it unknown; else the line's tag is the latest first tag of its
    changes. A trunk change of unknown containment may belong to any line, so it makes
    every line that is not open unknown, or the empty line when every line is open (it
    may belong to the next major). Untracked changes (another branch) are left out and
    listed; if nothing else remains, the empty line is unknown. A tag after ``as_of`` (a
    table written later than the input) did not exist yet: its change is untagged, on the
    line of that tag, because the table does not say which changes are trunk changes.
    """
    if not changes:
        return [LineTail("", NO_CODE, None, (), (), (), verify(bugs, None, as_of))]
    lines: dict[str, list[Row]] = {}
    floating: list[Row] = []  # unknown with no line: a trunk change, or not in the table
    untracked: list[int] = []
    for number in sorted(changes):
        row = table.get(number) or Row(number, "", UNKNOWN, None, NOT_IN_TABLE)
        if row.status == "tagged" and row.tag_at is not None and row.tag_at > as_of:
            row = Row(number, row.line, "untagged", None, "")
        if row.status == "untracked":
            untracked.append(number)
        elif row.status == UNKNOWN and not row.line:
            floating.append(row)
        else:
            lines.setdefault(row.line, []).append(row)
    every_open = all(any(r.status == "untagged" for r in rows) for rows in lines.values())
    if not lines or (floating and every_open and "" not in lines):
        lines[""] = []
    out: list[LineTail] = []
    for name, rows in lines.items():
        numbers = {r.change for r in rows}
        reasons: list[str] = []
        tag_at = None
        if any(r.status == "untagged" for r in rows):
            status = OPEN
        else:
            unknown = [r for r in rows if r.status == UNKNOWN] + floating
            if unknown or not rows:
                status = UNKNOWN
                reasons = sorted({r.reason or UNKNOWN for r in unknown})
                numbers.update(r.change for r in floating)
            else:
                status = TAGGED
                tag_at = max(r.tag_at for r in rows if r.tag_at is not None)
        if status == UNKNOWN and not reasons:
            reasons = ["untracked"]  # only untracked changes: no line to wait on
        out.append(
            LineTail(
                name,
                status,
                tag_at,
                tuple(sorted(numbers)),
                tuple(reasons),
                tuple(untracked),
                verify(bugs, tag_at, as_of),
            )
        )
    # Tagged lines by tag time, then the rest by name; the empty line last.
    out.sort(key=lambda t: (t.line == "", t.tag_at is None, t.tag_at or 0, t.line))
    return out
