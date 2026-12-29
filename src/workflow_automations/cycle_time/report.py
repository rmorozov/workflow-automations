"""Spans as CSV rows, and p50/p95 per team, activity and span kind.

Percentiles are linear interpolation between closest ranks (the pandas and numpy
default, "type 7"), computed over per-work-item totals: a work item with two
``review_wait`` spans contributes their sum once.
"""

from __future__ import annotations

import csv
import io
import math
from collections import defaultdict

from workflow_automations.cycle_time.model import ACTIVITIES, SECOND, format_time
from workflow_automations.cycle_time.spans import SPAN_KINDS, Result

SPAN_COLUMNS = [
    "wi_id",
    "team",
    "type",
    "kind",
    "round",
    "start_utc",
    "end_utc",
    "duration_s",
    "flags",
    "missing_labels",
]


def percentile(values: list[float], q: float) -> float:
    if not values:
        return math.nan
    ordered = sorted(values)
    pos = (len(ordered) - 1) * q
    low = math.floor(pos)
    high = min(low + 1, len(ordered) - 1)
    return ordered[low] + (ordered[high] - ordered[low]) * (pos - low)


def _seconds(us: int) -> int | float:
    return us // SECOND if us % SECOND == 0 else us / SECOND


def spans_csv(results: list[Result]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(SPAN_COLUMNS)
    for result in results:
        item = result.item
        rows = []
        if result.queue:
            rows.append(("queue", 0, *result.queue, (), ()))
        rows += [(s.kind, s.round, s.start, s.end, s.flags, s.missing) for s in result.spans]
        for kind, rnd, start, end, flags, missing in rows:
            writer.writerow(
                [
                    item.id,
                    item.team,
                    item.type,
                    kind,
                    rnd,
                    format_time(start),
                    format_time(end),
                    _seconds(end - start),
                    ";".join(flags),
                    ";".join(f"{change} {label}" for change, label in missing),
                ]
            )
    return out.getvalue()


def _closed(results: list[Result]) -> list[Result]:
    """The items percentiles are computed over: an open cycle has no cycle time yet."""
    return [r for r in results if r.cycle_time is not None and "open" not in r.flags]


def summary(results: list[Result]) -> list[dict]:
    """One row per team, activity and kind (plus ``cycle``): work items, p50, p95 in hours.

    An item that is not a Task has no activity and is grouped under its type.
    """
    totals: dict[tuple[str, str, str], dict[int, int]] = defaultdict(lambda: defaultdict(int))
    for result in _closed(results):
        group = (result.item.team, result.activity or result.item.type)
        totals[(*group, "cycle")][result.item.id] = result.cycle_time
        if result.queue:
            totals[(*group, "queue")][result.item.id] = result.queue[1] - result.queue[0]
        for span in result.spans:
            totals[(*group, span.kind)][result.item.id] += span.duration
    order = {kind: i for i, kind in enumerate(("queue",) + SPAN_KINDS + ("cycle",))}
    rank = {activity: i for i, activity in enumerate(ACTIVITIES)}

    def key(entry: tuple[tuple[str, str, str], dict[int, int]]) -> tuple:
        team, activity, kind = entry[0]
        return (team, rank.get(activity, len(rank)), activity, order[kind])

    rows = []
    for (team, activity, kind), per_item in sorted(totals.items(), key=key):
        values = [v / (3600 * SECOND) for v in per_item.values()]
        rows.append(
            {
                "team": team,
                "activity": activity,
                "kind": kind,
                "work_items": len(values),
                "p50_h": round(percentile(values, 0.5), 2),
                "p95_h": round(percentile(values, 0.95), 2),
            }
        )
    return rows


def task_notes(results: list[Result]) -> list[str]:
    """How far the split by activity can be trusted, as lines to print with the summary."""
    tasks: dict[str, list[Result]] = defaultdict(list)
    for result in _closed(results):
        if result.activity is not None:
            tasks[result.item.team].append(result)
    notes = []
    for team, items in sorted(tasks.items()):
        count = sum(r.activity == "unclassified" for r in items)
        notes.append(
            f"{team or 'No team'}: {count} of {len(items)} closed Tasks "
            f"unclassified ({count / len(items):.0%})"
        )
    flagged = [str(r.item.id) for r in results if "decomposition_with_topic" in r.flags]
    if flagged:
        notes.append(f"Decomposition Tasks with a topic: {', '.join(flagged)}")
    return notes


def summary_markdown(rows: list[dict]) -> str:
    lines = [
        "| Team | Activity | Kind | Work items | p50 h | p95 h |",
        "| --- | --- | --- | ---: | ---: | ---: |",
    ]
    for row in rows:
        cells = [row[column] for column in SUMMARY_COLUMNS]
        lines.append("| " + " | ".join(str(c) for c in cells) + " |")
    return "\n".join(lines) + "\n"


SUMMARY_COLUMNS = ["team", "activity", "kind", "work_items", "p50_h", "p95_h"]


def summary_csv(rows: list[dict]) -> str:
    out = io.StringIO()
    writer = csv.DictWriter(out, SUMMARY_COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue()
