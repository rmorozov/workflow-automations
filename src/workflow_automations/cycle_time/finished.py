"""``cycle-time finished``: open Tasks whose reviews are all over.

One Task can need several topics, so a merge never closes it. This command asks the
question instead: from the landing store it lists the Tasks that are still open although
every change that belongs to them is merged or abandoned and nothing has happened for some
days. It links by the rules of ``normalize`` and reads that command's options file, only
reads the store, and names no person and no title.

This module needs the ``cycle-time-ingest`` extra, like ``normalize``.
See docs/specs/cycle-time.md#finished-command.
"""

from __future__ import annotations

import argparse
import sqlite3
import sys
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from ..ado_common.updates import FIELD_STATE
from . import model, normalizing
from .cli import _write
from .ingest import ado, gerrit
from .ingest.gerrit import GerritChange
from .item import _check_output, _read_options
from .landing import SettingsError, listed, parse_time_option
from .normalize import NormalizeError, TopicChanges, read_topics, reverted_changes
from .normalize import _utc as utc
from .store import LandingError, LandingStore, RunInfo

TASK = "Task"
CLOSED, REMOVED = "Closed", "Removed"
DEFAULT_DAYS = 7
# What counts as work on a change; votes and comments don't.
_ACTIVITY = frozenset({"patchset", "merged", "abandoned", "restored", "wip", "ready"})


@dataclass(frozen=True)
class Row:
    id: int
    state: str
    merged: int  # merged changes of the Task's code topics
    reverted: int  # those of them that another merged change reverted
    branches: tuple[str, ...]
    last_activity: datetime
    idle: timedelta


@dataclass(frozen=True)
class Listing:
    rows: list[Row]
    warnings: list[str]
    items_until: datetime
    # Changes last updated in this window are landed; the start is unknown (None) for a
    # run that doesn't say what it asked for.
    changes_since: datetime | None
    changes_until: datetime


# ------------------------------------------------------------------------- finding


def find(
    store: LandingStore,
    *,
    as_of: datetime | None = None,
    quiet: timedelta = timedelta(days=DEFAULT_DAYS),
    reuse_gap: timedelta,
    spec_repos: Iterable[str] = (),
) -> Listing:
    """The Tasks that look finished, the longest idle first.

    Idle time is counted to the older of the last ADO landing and the end of the landed
    Gerrit window, which can be long before the landing itself.
    """
    with store.snapshot():
        seen = store.last_landed(as_of)
        missing = [name for name in (ado.SOURCE, gerrit.SOURCE) if name not in seen]
        if missing:
            raise SettingsError(
                f"{store.path} holds nothing from {' and '.join(missing)} up to the data end;"
                " both are needed"
            )
        items_until = utc(seen[ado.SOURCE], "landing")
        cutoff = max(items_until, utc(seen[gerrit.SOURCE], "landing")) if as_of is None else as_of
        runs = [r for r in store.runs(gerrit.SOURCE) if utc(r.started_at, "run") <= cutoff]
        topics, problems = read_topics(store, cutoff, reuse_gap)
        items = ado.read_items(store, cutoff)
    since, until, warnings = _window(runs)
    end = min(items_until, until)
    repos = frozenset(spec_repos)
    known = {c.repo for t in topics for c in t.changes}
    warnings += [f"spec-repo {name}: no landed change is in it" for name in sorted(repos - known)]
    if problems:
        warnings.append(
            f"problems in reading and linking reviews: {len(problems)}; a change with a malformed"
            " footer is not linked. cycle-time normalize shows them"
        )
    linked: dict[int, list[TopicChanges]] = defaultdict(list)
    for topic in topics:
        for wi_id in topic.wi_ids:
            linked[wi_id].append(topic)
    unlanded = sorted(set(linked) - {item.id for item in items})
    if unlanded:
        warnings.append(
            "work items that reviews link but that are not landed, so they can't be listed:"
            f" {listed(unlanded)}"
        )
    # A follow-up under the same topic string after the reuse gap is a topic of its own. When
    # it links nothing, it may still belong to the Task.
    unclaimed = {
        name for t in topics if not t.wi_ids and any(map(_is_open, t.changes)) for name in t.names
    }
    reverted = reverted_changes(topics)
    rows = []
    for item in items:
        if str(item.current(ado.FIELD_TYPE)).casefold() != TASK.casefold():
            continue
        state = item.current(FIELD_STATE)
        if state in (CLOSED, REMOVED):
            continue
        changes = [c for t in linked.get(item.id, ()) for c in t.changes]
        code = [c for t in linked.get(item.id, ()) if not _is_spec(t, repos) for c in t.changes]
        merged = [c for c in code if c.status == "MERGED"]
        if not merged or any(map(_is_open, changes)):
            continue
        if any(t.names & unclaimed for t in linked[item.id]):
            continue
        if state not in model.STATES:
            warnings.append(
                f"work item {item.id}: state {state!r} is not a cycle-time state; not listed"
            )
            continue
        changed_at = item.values(FIELD_STATE)[-1].changed_date
        try:
            last = max([utc(changed_at or "", "state"), *_activity(changes)])
        except NormalizeError:
            warnings.append(
                f"work item {item.id}: its last state change has no readable date; not listed"
            )
            continue
        if end - last < quiet:
            continue
        rows.append(
            Row(
                item.id,
                state,
                len(merged),
                sum(c.number in reverted for c in merged),
                tuple(sorted({c.branch for c in merged})),
                last,
                end - last,
            )
        )
    rows.sort(key=lambda r: (r.last_activity, r.id))
    return Listing(rows, warnings, items_until, since, until)


def _window(runs: list[RunInfo]) -> tuple[datetime | None, datetime, list[str]]:
    """From when to when Gerrit changes are landed, and warnings about what is doubtful.

    Only the landings that asked the same server the same question as the last one count: an
    older query may have left out a repository. A run that doesn't name its window (only a
    hand-built store has those) counts as complete when there is no other.
    """
    windowed = [r for r in runs if r.params.get("after") and r.params.get("before")]
    if not windowed:
        return None, max(utc(r.started_at, "run") for r in runs), []
    last = windowed[-1]
    same = [r for r in windowed if _question(r) == _question(last)]
    warnings = []
    if len(same) < len(windowed):
        warnings.append(
            f"{len(windowed) - len(same)} landings used another gerrit-query or server; only the"
            f" {len(same)} like the last one say which changes are landed"
        )
    windows = sorted(
        (
            utc(r.params["after"], "after"),
            min(utc(r.params["before"], "before"), utc(r.started_at, "run")),
        )
        for r in same
    )
    since, until = windows[0]
    gaps = []
    for after, before in windows[1:]:
        if after > until:
            gaps.append((after - until, until, after))
        until = max(until, before)
    if gaps:
        _, start, end = max(gaps)
        warnings.append(
            f"no landing asked Gerrit for changes last updated in {len(gaps)} gaps, the longest"
            f" from {gerrit.iso_utc(start)} to {gerrit.iso_utc(end)}; an open change may be missing"
        )
    ran = max(utc(r.started_at, "run") for r in same)
    if ran - until > normalizing.STALE:
        warnings.append(
            f"the landed Gerrit changes end at {gerrit.iso_utc(until)}, long before the last"
            f" landing at {gerrit.iso_utc(ran)}; land up to now to see every open change"
        )
    return since, until, warnings


def _question(run: RunInfo) -> tuple[object, object]:
    return run.params.get("base_url"), run.params.get("query")


def _is_open(change: GerritChange) -> bool:
    return change.status not in ("MERGED", "ABANDONED")


def _is_spec(topic: TopicChanges, repos: frozenset[str]) -> bool:
    return all(c.repo in repos for c in topic.changes)


def _activity(changes: Iterable[GerritChange]) -> list[datetime]:
    times = [utc(e.at, "event") for c in changes for e in c.events if e.kind in _ACTIVITY]
    # Gerrit gives the submit time also when its merge message is missing.
    return times + [utc(c.merged_at, "submitted") for c in changes if c.merged_at]


# -------------------------------------------------------------------------- output


def markdown(listing: Listing, days: int, now: datetime, spec_repos: Sequence[str] = ()) -> str:
    items, changes = listing.items_until, listing.changes_until
    lines = [
        "# Open Tasks that look finished",
        "",
        f"- Work items landed up to {gerrit.iso_utc(items)}, {_age(now - items)} ago.",
        f"- Gerrit changes landed up to {gerrit.iso_utc(changes)}, {_age(now - changes)} ago.",
    ]
    if listing.changes_since is not None:
        lines.append(
            f"- An open change last updated before {gerrit.iso_utc(listing.changes_since)} or"
            f" after {gerrit.iso_utc(changes)} can be missing, whenever it was uploaded."
        )
    if not spec_repos:
        lines.append("- No spec-repo is set, so a merged specification change counts as code.")
    lines += [
        f"- All linked changes are merged or abandoned, and nothing happened for {days} days"
        " before the older of these times.",
        "- A Task can still need a change that is not uploaded yet, such as one for a release"
        " line. Ask the team before closing it.",
        "",
    ]
    if not listing.rows:
        return "\n".join([*lines, "No Task looks finished."]) + "\n"
    lines += [
        "| Task | State | Merged changes | Reverted | Branches | Last activity | Days since |",
        "| ---: | --- | ---: | ---: | --- | --- | ---: |",
    ]
    for row in listing.rows:
        branches = ", ".join(row.branches).replace("|", "\\|")
        lines.append(
            f"| {row.id} | {row.state} | {row.merged} | {row.reverted} | {branches}"
            f" | {row.last_activity:%Y-%m-%d} | {row.idle.days} |"
        )
    return "\n".join(lines) + "\n"


def _age(age: timedelta) -> str:
    hours = max(0, int(age.total_seconds() // 3600))
    return f"{hours} h" if hours < 48 else f"{hours // 24} days"


# ------------------------------------------------------------------------- command


def _days(text: str) -> int:
    if not (text.isascii() and text.isdecimal()) or int(text) > 3650:
        raise argparse.ArgumentTypeError(f"{text!r} is not a number of days from 0 to 3650")
    return int(text)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cycle-time finished",
        description="List open Tasks whose linked changes are all merged or abandoned. Works"
        " offline, only reads the landing store and changes nothing in ADO.",
        allow_abbrev=False,
    )
    parser.add_argument(
        "--normalize-options",
        type=Path,
        metavar="FILE",
        required=True,
        help="options file of cycle-time normalize; its store, as-of, spec-repo and"
        " reuse-gap-days are used",
    )
    parser.add_argument(
        "--days",
        type=_days,
        default=DEFAULT_DAYS,
        metavar="N",
        help="days without an upload, merge or state change (default: %(default)s)",
    )
    parser.add_argument(
        "-o", "--output", type=Path, metavar="FILE", help="Markdown file (default: stdout)"
    )
    parser.add_argument("--overwrite", action="store_true", help="replace an existing output file")
    return parser


def main(argv: Sequence[str], clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:
    args = _parser().parse_args(argv[1:])
    try:
        settings_args = _read_options(normalizing, "normalize", args.normalize_options)
        if settings_args.store is None:
            raise SettingsError(f"--normalize-options {args.normalize_options} has no store")
        if settings_args.reuse_gap_days < 0:
            raise SettingsError("reuse-gap-days must not be negative")
        as_of = settings_args.as_of and parse_time_option(settings_args.as_of, "as-of")
        spec_repos = settings_args.spec_repo or ()
        if args.output is not None:
            _check_output(args.output, args.overwrite, [args, settings_args])
        with LandingStore.open(settings_args.store, readonly=True) as store:
            listing = find(
                store,
                as_of=as_of or None,
                quiet=timedelta(days=args.days),
                reuse_gap=normalizing.reuse_gap(settings_args),
                spec_repos=spec_repos,
            )
        for warning in listing.warnings:
            print(f"warning: {warning}", file=sys.stderr)
        _write(markdown(listing, args.days, clock(), spec_repos), args.output, args.overwrite)
    except (
        LandingError,
        ValueError,
        OverflowError,
        gerrit.GerritError,
        sqlite3.Error,
        OSError,
    ) as exc:
        print(f"cycle-time: {exc}", file=sys.stderr)
        return 2
    return 0
