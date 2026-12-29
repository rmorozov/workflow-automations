"""Flow per team and month (or ISO week) of closing, over Tasks and Bugs (CT-031).

One row per team and period: medians of start to merge, review wait, CI wait and rework, and
the Bugs reported meanwhile (CT-035).
The rules are in docs/specs/cycle-time.md#flow-by-period. Nothing here but a team name can
identify a work item, and ``TeamKey`` replaces those with numbers.
"""

from __future__ import annotations

import csv
import datetime as dt
import io
import random
import re
from collections import Counter
from collections.abc import Iterable
from dataclasses import dataclass, replace
from pathlib import Path

from workflow_automations.cycle_time.model import REVIEW_LABEL, SECOND, InputError, Topic
from workflow_automations.cycle_time.report import percentile
from workflow_automations.cycle_time.spans import CI_WAIT_KINDS, Result, completed_at

PERIODS = ("month", "week")
TYPES = ("Task", "Bug")
ALL_TEAMS = "All teams"
NO_TEAM = "No team"
MIN_CELL = 5
CI_COVERAGE = 0.8  # below this share of merged items with CI data, a period is flagged
LATE_START = 0.2  # from this share of items coded before their first Active, it is flagged
SETTLED_QUANTILE = 0.9
HOUR = 3600 * SECOND
DAY = 24 * HOUR
LATE_VOTE = HOUR  # CI votes when its run ends; later than this, the run is one we miss
_EPOCH = dt.date(1970, 1, 1)

COLUMNS = [
    "team",
    "type",
    "period",
    "closed",
    "cycle_p50_h",
    "merged",
    "start_to_merge_p50_h",
    "first_upload_p50_h",
    "late_start_share",
    "ci_share",
    "review_wait_p50_h",
    "ci_wait_p50_h",
    "rework_p50_h",
    "rework_share",
    "in_progress",
    "in_progress_age_p50_h",
    "bugs_reported",
    "bugs_per_10_tasks",
    "flags",
]
HEADINGS = {
    "type": "Type",
    "period": "Period",
    "closed": "Closed",
    "cycle_p50_h": "Start to close h",
    "merged": "Merged",
    "start_to_merge_p50_h": "Start to merge h",
    "first_upload_p50_h": "Start to first upload h",
    "late_start_share": "Started late",
    "ci_share": "With CI data",
    "review_wait_p50_h": "Review wait h",
    "ci_wait_p50_h": "CI wait h",
    "rework_p50_h": "Rework h",
    "rework_share": "Had rework",
    "in_progress": "In progress",
    "in_progress_age_p50_h": "Their age h",
    "bugs_reported": "Bugs reported",
    "bugs_per_10_tasks": "Bugs per 10 merged Tasks",
    "flags": "Flags",
}
# Without every open item in the input these would fall towards the end by themselves.
NEED_OPEN = ("in_progress", "in_progress_age_p50_h", "bugs_reported", "bugs_per_10_tasks")
FLAG_NOTES = {
    "partial": "the period isn't over in this data",
    "unsettled": "one in ten items started in this period is still open, or could be by the team's"
    " usual times; the fast ones close first, so don't call it faster yet",
    "small": "too few closed or merged items to show their hours",
    "late_start": f"{LATE_START:.0%} or more of the items had code before they were set Active,"
    " so start to merge and start to close miss work",
    "ci_missing": "too few items with CI data: review, CI and rework can't be told apart",
    "ci_gaps": f"under {CI_COVERAGE:.0%} of the merged items have CI data; the split covers those",
}


@dataclass(frozen=True)
class Item:
    team: str
    type: str
    start: int
    end: int
    open: bool
    cutoff: int
    # First Active to the completion of the critical topic; None without merged code.
    to_merge: int | None = None
    to_upload: int | None = None  # first Active to the first change event, never below zero
    # (review wait, CI wait, rework); None when the item's CI data is missing.
    split: tuple[int, int, int] | None = None
    merged: bool = False  # merged code by the close, even before the first Active
    late: bool = False  # Gerrit or CI activity before the first Active


@dataclass
class Trend:
    rows: list[dict]
    notes: list[str]
    teams: list[str]  # team names in the rows, without ALL_TEAMS and NO_TEAM


# ---------------------------------------------------------------------------
# Periods
# ---------------------------------------------------------------------------


def _date(us: int) -> dt.date:
    return _EPOCH + dt.timedelta(days=us // DAY)


def _us(day: dt.date) -> int:
    return (day - _EPOCH).days * DAY


def first_day(day: dt.date, period: str) -> dt.date:
    return day.replace(day=1) if period == "month" else day - dt.timedelta(days=day.weekday())


def _next(day: dt.date, period: str) -> dt.date:
    if period == "week":
        return day + dt.timedelta(days=7)
    return (day.replace(day=1) + dt.timedelta(days=32)).replace(day=1)


def label(day: dt.date, period: str) -> str:
    if period == "month":
        return f"{day:%Y-%m}"
    year, week, _ = day.isocalendar()
    return f"{year}-W{week:02}"


# ---------------------------------------------------------------------------
# Items
# ---------------------------------------------------------------------------


def _has_ci(result: Result, topic: Topic, end: int) -> bool:
    """Whether the topic's known builds reach from its first CI vote to its last.

    ADO deletes runs by age, so an item can keep only its last builds; a landing that failed
    or was too early leaves only the first. A CI vote more than a day before the first
    known build, or an hour after the last, shows either; a day, because some labels may be set by
    something faster than, or other than, a pipeline run.
    """
    builds = [b for b in topic.builds if b.queued_at < end]
    if not builds:
        return False
    first = min(b.queued_at for b in builds)
    last = max(b.finished_at or b.queued_at for b in builds)
    rules = result.label_rules
    for change in topic.changes:
        required = rules.required(change.repo, change.branch) if rules else None
        for event in change.events:
            if event.kind != "vote" or event.label == REVIEW_LABEL or event.value == 0:
                continue
            if required is not None and event.label not in required:
                continue
            if event.at <= end and not first - DAY <= event.at <= last + LATE_VOTE:
                return False
    return True


def _item(result: Result) -> Item:
    item = result.item
    base = Item(
        item.team.strip() or NO_TEAM,
        item.type,
        result.cycle_start,
        result.cycle_end,
        "open" in result.flags,
        result.cutoff,
    )
    topic = next((t for t in result.topics if t.id == result.critical_topic), None)
    done = completed_at(topic, base.end) if topic is not None else None
    if done is None:
        return base
    base = replace(base, merged=True, late="activity_before_active" in result.flags)
    if done <= base.start:
        return base
    split = None
    if _has_ci(result, topic, done):
        totals = {"review": 0, "ci": 0, "rework": 0}
        for span in result.spans:
            if span.kind == "review_wait":
                totals["review"] += span.duration
            elif span.kind in CI_WAIT_KINDS:
                totals["ci"] += span.duration
            elif span.kind == "rework":
                totals["rework"] += span.duration
        split = (totals["review"], totals["ci"], totals["rework"])
    uploaded = min(e.at for c in topic.changes for e in c.events)
    return replace(
        base,
        to_merge=done - base.start,
        to_upload=max(uploaded - base.start, 0),
        split=split,
    )


# ---------------------------------------------------------------------------
# Rows
# ---------------------------------------------------------------------------


def _median_h(values: Iterable[int], min_cell: int) -> float | None:
    hours = [v / HOUR for v in values]
    return round(percentile(hours, 0.5), 2) if len(hours) >= min_cell else None


def _count(number: int, min_cell: int) -> int | None:
    """A count, or None when it is withheld; zero hides nothing."""
    return number if number == 0 or number >= min_cell else None


def _at_least(number: int, min_cell: int) -> str:
    return str(number) if number >= min_cell else f"fewer than {min_cell}"


@dataclass(frozen=True)
class Report:
    """A Bug as somebody reported it: also one that nobody has started."""

    team: str
    at: int  # its creation, or its first known state when that isn't in the input
    cutoff: int


def _reported(result: Result) -> Report:
    item = result.item
    created = item.history.created_at if item.history is not None else None
    at = item.states[0].at if created is None else created
    return Report(item.team.strip() or NO_TEAM, at, result.cutoff)


def _row(
    items: list[Item],
    closed: list[Item],
    bugs: int | None,
    bugs_as_of: int,
    start: int,
    end: int,
    as_of: int,
    horizon: float,
    min_cell: int,
    with_open: bool,
) -> dict:
    merged = [i for i in closed if i.to_merge is not None]
    split = [i.split for i in merged if i.split is not None]
    coded = [i for i in closed if i.merged]
    late = sum(i.late for i in coded) / len(coded) if len(coded) >= min_cell else None
    started = [i for i in items if start <= i.start < end]
    still_open = sum(i.open for i in started)
    flags = []
    if end > as_of or (bugs is not None and start < bugs_as_of < end):
        flags.append("partial")
    if end <= as_of and (
        as_of - end < horizon or still_open > (1 - SETTLED_QUANTILE) * len(started)
    ):
        flags.append("unsettled")
    if 0 < len(closed) < min_cell or 0 < len(merged) < min_cell:
        flags.append("small")
    if late is not None and late >= LATE_START:
        flags.append("late_start")
    enough = len(merged) >= min_cell
    if enough and len(split) < min_cell:
        flags.append("ci_missing")
    elif enough and len(split) < CI_COVERAGE * len(merged):
        flags.append("ci_gaps")
    seen = min(end, as_of)
    with_open = with_open and start < as_of  # nobody looked after as_of
    if start >= min(as_of, bugs_as_of):
        bugs = None
    # Closed Tasks with merged code, or a team that merges less would look better.
    tasks = sum(i.type == "Task" for i in coded)
    ages = [seen - i.start for i in items if i.start < seen and (i.open or i.end > seen)]
    return {
        "closed": _count(len(closed), min_cell),
        "cycle_p50_h": _median_h((i.end - i.start for i in closed), min_cell),
        "merged": _count(len(merged), min_cell),
        "start_to_merge_p50_h": _median_h((i.to_merge for i in merged), min_cell),
        "first_upload_p50_h": _median_h((i.to_upload for i in merged), min_cell),
        "late_start_share": None if late is None else round(late, 2),
        "ci_share": round(len(split) / len(merged), 2)
        if enough and _count(len(split), min_cell) is not None
        else None,
        "review_wait_p50_h": _median_h((s[0] for s in split), min_cell),
        "ci_wait_p50_h": _median_h((s[1] for s in split), min_cell),
        "rework_p50_h": _median_h((s[2] for s in split), min_cell),
        "rework_share": round(sum(s[2] > 0 for s in split) / len(split), 2)
        if len(split) >= min_cell
        else None,
        "in_progress": _count(len(ages), min_cell) if with_open else None,
        "in_progress_age_p50_h": _median_h(ages, min_cell) if with_open else None,
        "bugs_reported": None if bugs is None else _count(bugs, min_cell),
        "bugs_per_10_tasks": round(10 * bugs / tasks, 1)
        if bugs is not None and _count(bugs, min_cell) is not None and tasks >= max(min_cell, 1)
        else None,
        "flags": flags,
    }


def compute_trend(
    results: list[Result],
    period: str = "month",
    since: dt.date | None = None,
    min_cell: int = MIN_CELL,
    by_type: bool = False,
    with_open: bool = False,
) -> Trend:
    """Rows per team and period of closing, then the same for all teams together.

    ``with_open`` says that the results hold every item open now. The data can't show that,
    and work in progress counted without them would fall towards the end by itself.
    """
    known = [r for r in results if r.item.type in TYPES]
    planning = sum(r.activity == "decomposition" for r in known)
    items = [_item(r) for r in known if r.activity != "decomposition" and r.cycle_start is not None]
    bugs = [_reported(r) for r in known if r.item.type == "Bug"] if with_open else []
    first = first_day(since, period) if since else None
    closed = [i for i in items if not i.open and (first is None or i.end >= _us(first))]
    notes = []
    if len(known) < len(results):
        other = _at_least(len(results) - len(known), min_cell)
        notes.append(f"Left out, neither Task nor Bug: {other}")
    if planning:
        notes.append(
            "Left out, decomposition Tasks (they produce Tasks, not code):"
            f" {_at_least(planning, min_cell)}"
        )
    never = sum(
        r.cycle_start is None
        and r.item.states[-1].state == "Closed"
        and (first is None or r.item.states[-1].at >= _us(first))
        for r in known
        if r.activity != "decomposition"
    )
    if never:
        notes.append(
            f"Left out, closed but never Active, so without a start: {_at_least(never, min_cell)}"
        )
    if not closed:
        notes.append("No closed Task or Bug to show")
        return Trend([], notes, [])

    if any(i.team == ALL_TEAMS for i in items):
        raise InputError(f"a team is named {ALL_TEAMS!r}, like the rows for all teams together")
    if not with_open:
        notes.append(
            "Work in progress isn't shown. If the input lacks items that are open now, a recent"
            " period can look faster than it is without being flagged `unsettled`: land every open"
            " item, then pass --with-open"
        )
    elif not any(i.open for i in items):
        notes.append(
            "--with-open was given but no item is open: if some are, work in progress is wrong and"
            " a recent period can look faster than it is"
        )
    if with_open:
        notes.append(
            "Bugs count in the period they were reported in, for the team that has them now. The"
            " data doesn't say which change caused a Bug, and testing before a release finds more:"
            " compare periods at the same point of the release cycle"
        )
    notes.append(
        "A work item set Active when its code is nearly ready looks faster without being so: check"
        " that start to first upload doesn't fall alone"
    )
    if first is None:
        notes.append(
            f"The first {period} may hold only part of its closed items: pass --from with the first"
            f" {period} landed in full"
        )
    starts = [first or first_day(_date(min(i.end for i in closed)), period)]

    def last_day(members: list[Item]) -> dt.date:
        return _date(max(max(i.cutoff - 1, 0 if i.open else i.end) for i in members))

    while _next(starts[-1], period) <= last_day(items):
        starts.append(_next(starts[-1], period))

    teams = sorted({i.team for i in items} - {NO_TEAM})
    groups: list[str | None] = [*teams]
    if any(i.team == NO_TEAM for i in items):
        groups.append(NO_TEAM)
    shown_from = _us(starts[0])
    if len(groups) > 1 or any(b.team not in groups and b.at >= shown_from for b in bugs):
        groups.append(None)
    rows: list[dict] = []
    shown: list[str] = []
    hidden = 0
    for group in groups:
        members = [i for i in items if group is None or i.team == group]
        done = [i for i in closed if group is None or i.team == group]
        as_of = min(i.cutoff for i in members)
        times = [float(i.end - i.start) for i in done]
        horizon = percentile(times, SETTLED_QUANTILE) if times else 0
        own = [b for b in bugs if group is None or b.team == group]
        bugs_as_of = min((b.cutoff for b in own), default=as_of)
        reported = Counter(first_day(_date(b.at), period) for b in own)
        table = []
        for kind in ("all", *TYPES) if by_type else ("all",):
            typed = [i for i in members if kind in ("all", i.type)]
            by_start: dict[dt.date, list[Item]] = {day: [] for day in starts}
            for i in done:
                if kind in ("all", i.type):
                    by_start[first_day(_date(i.end), period)].append(i)
            for day in starts:
                if day > last_day(members):
                    break  # the team's own data ends here
                end = _us(_next(day, period))
                values = _row(
                    typed,
                    by_start[day],
                    None if kind == "Task" or not with_open else reported[day],
                    bugs_as_of,
                    _us(day),
                    end,
                    as_of,
                    horizon,
                    min_cell,
                    with_open,
                )
                table.append(
                    {
                        "team": ALL_TEAMS if group is None else group,
                        "type": kind,
                        "period": label(day, period),
                        **values,
                    }
                )
        if group is not None and not any(row["closed"] for row in table):
            hidden += group != NO_TEAM or len(groups) == 1
            continue
        rows += table
        if group not in (None, NO_TEAM):
            shown.append(group)
    if hidden:
        notes.append(
            f"Teams that never closed {min_cell} items in one {period}, counted only under"
            f" {ALL_TEAMS}: {hidden}"
            if len(groups) > 1
            else f"No {period} has {min_cell} closed items"
        )
    return Trend(rows, notes, shown)


# ---------------------------------------------------------------------------
# Team numbers
# ---------------------------------------------------------------------------

KEY_COLUMNS = ["key", "team"]


def read_team_key(path: Path) -> dict[str, str]:
    """Team name to number (``T1``), from the file ``team_key_tsv`` writes."""
    if not path.exists():
        return {}
    try:
        with path.open(encoding="utf-8-sig", newline="") as handle:
            rows = list(csv.reader(handle, delimiter="\t"))
    except (UnicodeDecodeError, csv.Error) as exc:
        raise InputError(f"{path}: not a team key: not UTF-8 text with tabs") from exc
    if not rows or rows[0] != KEY_COLUMNS:
        raise InputError(f"{path}: not a team key: the first line must be key<TAB>team")
    keys: dict[str, str] = {}
    for number, row in enumerate(rows[1:], start=2):
        if len(row) != 2 or not re.fullmatch(r"T[1-9][0-9]*", row[0]) or not row[1]:
            raise InputError(f"{path}: line {number}: must be a number such as T1, a tab, a team")
        if row[1] in (ALL_TEAMS, NO_TEAM):
            raise InputError(f"{path}: line {number}: {row[1]!r} is not a team")
        if row[1] in keys or row[0] in keys.values():
            raise InputError(f"{path}: line {number}: repeated number or team")
        keys[row[1]] = row[0]
    return keys


def extend_team_key(keys: dict[str, str], teams: Iterable[str]) -> dict[str, str]:
    """The key with the new teams added after the highest number; old numbers never move.

    New teams come in random order: in name order, who knows the names could undo the key.
    """
    result = dict(keys)
    number = max((int(key[1:]) for key in keys.values()), default=0)
    new = sorted(set(teams) - keys.keys())
    random.SystemRandom().shuffle(new)
    for team in new:
        number += 1
        result[team] = f"T{number}"
    return result


def team_key_tsv(keys: dict[str, str]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, delimiter="\t", lineterminator="\n")
    writer.writerow(KEY_COLUMNS)
    writer.writerows((key, team) for team, key in keys.items())
    return out.getvalue()


def with_team_key(trend: Trend, keys: dict[str, str]) -> Trend:
    """The trend with numbers for team names, in the order of the numbers."""
    rows = [{**row, "team": keys.get(row["team"], row["team"])} for row in trend.rows]
    order = {key: int(key[1:]) for key in keys.values()}
    rows.sort(key=lambda row: order.get(row["team"], len(rows) + max(order.values(), default=0)))
    return Trend(rows, trend.notes, trend.teams)


# ---------------------------------------------------------------------------
# Output
# ---------------------------------------------------------------------------


def trend_csv(trend: Trend) -> str:
    """Every row; a withheld or unknown cell is empty, so a chart breaks its line there."""
    out = io.StringIO()
    writer = csv.DictWriter(out, COLUMNS, lineterminator="\n")
    writer.writeheader()
    for row in trend.rows:
        writer.writerow({**row, "flags": ";".join(row["flags"])})
    return out.getvalue()


def legend(trend: Trend) -> list[str]:
    used = {flag for row in trend.rows for flag in row["flags"]}
    return [f"`{flag}`: {text}" for flag, text in FLAG_NOTES.items() if flag in used]


def trend_markdown(trend: Trend, min_cell: int = MIN_CELL, with_open: bool = False) -> str:
    """One table per team, then the notes and the flags used."""
    typed = any(row["type"] != "all" for row in trend.rows)
    columns = [c for c in COLUMNS[1:] if typed or c != "type"]
    if not with_open:
        columns = [c for c in columns if c not in NEED_OPEN]

    def cell(row: dict, column: str) -> str:
        value = row[column]
        if column == "flags":
            return ", ".join(value)
        if value is None:
            return f"<{min_cell}" if column in ("closed", "merged") else "–"
        return f"{value:.0%}" if column.endswith("_share") else str(value)

    lines: list[str] = []
    team = None
    for row in trend.rows:
        if row["team"] != team:
            team = row["team"]
            aligns = ["---" if c in ("type", "period", "flags") else "---:" for c in columns]
            lines += ["", f"## {team}", ""] if lines else [f"## {team}", ""]
            lines.append("| " + " | ".join(HEADINGS[c] for c in columns) + " |")
            lines.append("| " + " | ".join(aligns) + " |")
        lines.append("| " + " | ".join(cell(row, c) for c in columns) + " |")
    notes = trend.notes + legend(trend)
    if notes:
        lines += ["", *(f"- {note}" for note in notes)] if lines else [f"- {n}" for n in notes]
    return "\n".join(lines) + "\n"
