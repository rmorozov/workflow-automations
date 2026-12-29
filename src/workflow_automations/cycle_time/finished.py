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
from .landing import SettingsError
from .normalize import NormalizeError, TopicChanges, read_topics, reverted_changes
from .normalize import _utc as utc
from .store import LandingError, LandingStore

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
    landed: dict[str, datetime]  # source → when it last landed, up to the data end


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

    Idle time is counted to the older of the last ADO and the last Gerrit landing: what
    happened after it may not be in the store.
    """
    with store.snapshot():
        seen = store.last_landed(as_of)
        missing = [name for name in (ado.SOURCE, gerrit.SOURCE) if name not in seen]
        if missing:
            raise SettingsError(
                f"{store.path} holds nothing from {' and '.join(missing)} up to the data end;"
                " both are needed"
            )
        landed = {name: utc(seen[name], "landing") for name in (ado.SOURCE, gerrit.SOURCE)}
        cutoff = max(landed.values()) if as_of is None else as_of
        topics = read_topics(store, cutoff, reuse_gap)
        items = ado.read_items(store, cutoff)
    end = min(landed.values())
    repos = frozenset(spec_repos)
    linked: dict[int, list[TopicChanges]] = defaultdict(list)
    for topic in topics:
        for wi_id in topic.wi_ids:
            linked[wi_id].append(topic)
    reverted = reverted_changes(topics)
    rows, warnings = [], []
    for item in items:
        if str(item.current(ado.FIELD_TYPE)).casefold() != TASK.casefold():
            continue
        state = item.current(FIELD_STATE)
        if state in (CLOSED, REMOVED):
            continue
        changes = [c for t in linked.get(item.id, ()) for c in t.changes]
        code = [c for t in linked.get(item.id, ()) if not _is_spec(t, repos) for c in t.changes]
        merged = [c for c in code if c.status == "MERGED"]
        if not merged or any(c.status not in ("MERGED", "ABANDONED") for c in changes):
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
    return Listing(rows, warnings, landed)


def _is_spec(topic: TopicChanges, repos: frozenset[str]) -> bool:
    return all(c.repo in repos for c in topic.changes)


def _activity(changes: Iterable[GerritChange]) -> list[datetime]:
    times = [utc(e.at, "event") for c in changes for e in c.events if e.kind in _ACTIVITY]
    # Gerrit gives the submit time also when its merge message is missing.
    return times + [utc(c.merged_at, "submitted") for c in changes if c.merged_at]


# -------------------------------------------------------------------------- output


def markdown(listing: Listing, days: int, now: datetime) -> str:
    names = {ado.SOURCE: "Work items", gerrit.SOURCE: "Gerrit changes"}
    lines = ["# Open Tasks that look finished", ""]
    for source, at in listing.landed.items():
        lines.append(f"- {names[source]} landed up to {gerrit.iso_utc(at)}, {_age(now - at)} ago.")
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
        settings = normalizing.settings_from(settings_args)
        if args.output is not None:
            _check_output(args.output, args.overwrite, [args, settings_args])
        with LandingStore.open(settings_args.store, readonly=True) as store:
            listing = find(
                store,
                as_of=settings.as_of,
                quiet=timedelta(days=args.days),
                reuse_gap=normalizing.reuse_gap(settings_args),
                spec_repos=settings_args.spec_repo or (),
            )
        for warning in listing.warnings:
            print(f"warning: {warning}", file=sys.stderr)
        _write(markdown(listing, args.days, clock()), args.output, args.overwrite)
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
