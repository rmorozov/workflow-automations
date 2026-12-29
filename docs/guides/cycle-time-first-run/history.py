"""Land past history in chunks: CI runs and reviews month by month, work items 200 at a time.

Run it again after a failure or an interruption. The landing store itself says what has
arrived, so finished chunks are skipped and a changed query or a new store starts over.
The guide is ../cycle-time-first-run.md, step 6.
"""

import argparse
import sys
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path

from workflow_automations.ado_common import options
from workflow_automations.cycle_time import landing
from workflow_automations.cycle_time.store import LandingStore

# The first month in which coding agents were common in your teams (an example value).
AGENTS_COMMON = "2026-10"
# Months to compare before it, and months landed before those: work closed in the first
# compared month was reviewed and built earlier.
BEFORE = 7
LEAD_IN = 2

CONF = "work/land.conf"
IDS = "work/all-ids.txt"  # one work item ID per line
LOG = Path("work/history.log")
SIZE = 200  # work items per chunk


def utc_now():
    return datetime.now(UTC)


def local_time(text):
    return datetime.fromisoformat(text).astimezone(UTC)


def month_start(month, plus=0):
    """The first moment of ``month`` (YYYY-MM), moved by ``plus`` months."""
    at = datetime.strptime(month, "%Y-%m")
    year, index = divmod(at.year * 12 + at.month - 1 + plus, 12)
    return datetime(year, index + 1, 1, tzinfo=UTC)


def covers(run, low, high, since, until):
    """Whether ``run`` holds the window; it can't hold what came after the run itself."""
    end = min(map(datetime.fromisoformat, (high, run.started_at)))
    return datetime.fromisoformat(low) <= since and until <= end


def has_reviews(runs, wanted, since, until):
    return any(
        (run.params["base_url"], run.params["query"]) == (wanted.url, wanted.query)
        and covers(run, run.params["after"], run.params["before"], since, until)
        for run in runs
    )


def has_builds(runs, wanted, since, until):
    for run in runs:
        have = run.params
        if have["project"] != wanted.project or not have["max_time"]:
            continue
        if have["definitions"] is not None and (
            wanted.definitions is None or not set(wanted.definitions) <= set(have["definitions"])
        ):
            continue
        if covers(run, have["min_time"], have["max_time"], since, until):
            return True
    return False


def landed_items(runs, wanted):
    """IDs whose history the store has, with today's fields."""
    found = set()
    for run in runs:
        have = run.params
        if have["project"] == wanted.project and (
            set(wanted.fields.requested()) <= set(have["fields"])
        ):
            found |= set(have["ids"]) - set(have["missing"])
    return found


class Lander:
    def __init__(self, store, log):
        self.store, self.log = store, log
        self.failed = self.in_a_row = 0

    def land(self, label, settings):
        print(f"{datetime.now():%H:%M} {label}", flush=True)
        (outcome,) = landing.run(settings, self.store, lambda text: None)
        # The log keeps server replies and IDs; the terminal shows counts only.
        print(f"== {label}: {outcome.text}", *outcome.problems, sep="\n", file=self.log, flush=True)
        if outcome.ok:
            self.in_a_row = 0
            print(f"  landed {outcome.text}", flush=True)
            return
        self.failed += 1
        self.in_a_row += 1
        print(f"  FAILED, see the end of {LOG}", file=sys.stderr, flush=True)
        if self.in_a_row == 3:
            sys.exit("three failures in a row: fix the cause (an expired ticket?), run this again")


def main(argv=None, clock=utc_now):
    now = clock()
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument(
        "--again-since",
        type=local_time,
        metavar="YYYY-MM-DD[THH:MM]",
        help="read everything again that was last read before this moment (local time)",
    )
    # What was read before this moment doesn't count.
    valid = parser.parse_args(argv).again_since or datetime.min.replace(tzinfo=UTC)
    if valid > now:
        parser.error("--again-since is in the future")
    try:
        first = month_start(AGENTS_COMMON, -BEFORE - LEAD_IN)
        if month_start(AGENTS_COMMON) > now:
            raise ValueError("AGENTS_COMMON is in the future")
        # The command line wins over the file. The weekly query must not run with every chunk.
        command = ["land", "--options", CONF, "--ado-ids", IDS, "--since", "1d"]
        for source in (landing.WORK_ITEMS, landing.GERRIT, landing.PIPELINES):
            command += ["--only", source]
        settings = landing.settings_from(options.parse(landing._parser()[0], command)[0], now)
        items = replace(settings.work_items, queries=[], spec_items=None)
        if settings.store is None:
            raise ValueError(f"{CONF} names no store")
        if not items.ids:
            raise ValueError(f"{IDS} has no IDs; see step 6 of the guide")
        opened = LandingStore.open if settings.store.exists() else LandingStore.create
        store = opened(settings.store)
    except (ValueError, OSError, landing.gerrit.GerritError) as exc:
        print(f"history.py: {exc}", file=sys.stderr)
        return 2

    empty = replace(settings, work_items=None, gerrit=None, pipelines=None, logs=None)
    compared = month_start(f"{first:%Y-%m}", LEAD_IN)
    print(f"landing from {first:%Y-%m-%d}; compare months from {compared:%Y-%m}")
    with store, LOG.open("a", encoding="utf-8") as log:
        lander = Lander(store, log)

        def runs(source):
            return [r for r in store.runs(source) if datetime.fromisoformat(r.started_at) >= valid]

        # CI runs first: ADO deletes old ones, so every day can cost some.
        for source, adapter, done in (
            (landing.PIPELINES, landing.pipelines, has_builds),
            (landing.GERRIT, landing.gerrit, has_reviews),
        ):
            wanted = getattr(settings, source)
            start = first
            # The clock is read again each time: a review that somebody touches while this runs
            # moves out of its old month and into the last one.
            while start <= (now := clock()):
                end = month_start(f"{start:%Y-%m}", 1)
                # A day of overlap, so that nothing falls between two chunks.
                since, until = start - timedelta(days=1), min(end, now)
                if not done(runs(adapter.SOURCE), wanted, since, until):
                    label = f"{source} {start:%Y-%m}{' (so far)' if end > now else ''}"
                    window = replace(empty, since=since, until=until, **{source: wanted})
                    lander.land(label, window)
                start = end

        have = landed_items(runs(landing.ado.SOURCE), items)
        todo = [wi_id for wi_id in items.ids if wi_id not in have]
        for at in range(0, len(todo), SIZE):
            chunk = replace(items, ids=todo[at : at + SIZE])
            label = f"work items {at + 1} to {at + len(chunk.ids)} of {len(todo)}"
            lander.land(label, replace(empty, work_items=chunk))
        absent = sorted(set(items.ids) - landed_items(runs(landing.ado.SOURCE), items))
        if absent and not lander.failed:
            print("== not returned by ADO:", *absent, file=log)

    if lander.failed:
        print(f"{lander.failed} chunks failed; run this again for those", file=sys.stderr)
        return 1
    if absent:
        print(f"ADO did not return {len(absent)} work items (deleted, or no access): IDs in {LOG}")
    print("history landed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
