"""cycle-time command line: spans, trace and report from normalized input files, and
nightly and release containment from the landing store and local clones.

``land`` loads that store, ``normalize`` turns it into an input file and ``item`` traces one
work item from it. They read options files, which needs an extra, so each has its own module
(``landing.py``, ``normalizing.py``, ``item.py``), imported when it runs."""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import sys
import tempfile
from pathlib import Path

from workflow_automations.cycle_time import (
    containment,
    events,
    execution_view,
    model,
    perfetto,
    release,
    release_tail,
    report,
    srs,
    trend,
)
from workflow_automations.cycle_time.spans import compute
from workflow_automations.cycle_time.store import LandingError, LandingStore


def _prefix(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("must not be empty: it would match every title")
    return value


def _min_cell(value: str) -> int:
    try:
        number = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be an integer") from exc
    if number < 1:
        raise argparse.ArgumentTypeError("must be at least 1")
    return number


def _since(value: str) -> dt.date:
    try:
        return dt.date.fromisoformat(f"{value}-01" if len(value) == 7 else value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be YYYY-MM or YYYY-MM-DD") from exc


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cycle-time",
        description="Split work-item cycle time into spans from ADO, Gerrit and CI data."
        " Every command but land and item --land-options works offline.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("inputs", nargs="+", type=Path, help="cycle-time input JSON files")
        p.add_argument(
            "--view",
            type=Path,
            metavar="DIR",
            help="backlog-sync execution view: its tiers and SRS links replace the input's",
        )

    def output(p: argparse.ArgumentParser, required: bool) -> None:
        p.add_argument("-o", "--output", type=Path, required=required, help="output file")
        p.add_argument("--overwrite", action="store_true", help="replace an existing output file")

    def activity(p: argparse.ArgumentParser) -> None:
        p.add_argument(
            "--decomposition-prefix",
            type=_prefix,
            default=model.DECOMPOSITION_PREFIX,
            metavar="TEXT",
            help="title prefix of Tasks that produce Tasks, any case (default: %(default)s)",
        )

    spans = sub.add_parser("spans", help="write every span as CSV")
    common(spans)
    output(spans, required=False)
    trace = sub.add_parser("trace", help="write a Chrome JSON trace for the Perfetto UI")
    common(trace)
    output(trace, required=True)
    activity(trace)
    trace.add_argument("--mode", choices=perfetto.MODES, default="calendar")
    rep = sub.add_parser("report", help="p50/p95 hours per team, activity and span kind")
    common(rep)
    output(rep, required=False)
    activity(rep)
    rep.add_argument("--csv", action="store_true", help="CSV instead of a Markdown table")
    flow = sub.add_parser(
        "trend", help="median hours per team and month: start to merge, review, CI and rework"
    )
    flow.add_argument("inputs", nargs="+", type=Path, help="cycle-time input JSON files")
    output(flow, required=False)
    activity(flow)
    flow.add_argument(
        "--period",
        choices=trend.PERIODS,
        default="month",
        help="calendar month or ISO week of closing, in UTC (default: %(default)s)",
    )
    flow.add_argument(
        "--from",
        dest="since",
        type=_since,
        metavar="DATE",
        help="first period to show: YYYY-MM, or YYYY-MM-DD for the period with that day",
    )
    flow.add_argument(
        "--with-open",
        action="store_true",
        help="the inputs hold every item open now: also show work in progress, its age"
        " and the Bugs reported",
    )
    flow.add_argument("--by-type", action="store_true", help="also show Tasks and Bugs apart")
    flow.add_argument(
        "--min-cell",
        type=_min_cell,
        default=trend.MIN_CELL,
        metavar="N",
        help="withhold a group with fewer work items (default: %(default)s)",
    )
    flow.add_argument(
        "--team-key",
        type=Path,
        metavar="FILE",
        help="print T1, T2 for teams; the names go to FILE, which new teams are added to",
    )
    flow.add_argument("--csv", action="store_true", help="CSV instead of Markdown tables")
    stages = sub.add_parser("srs", help="SRS lead time stages L0 to L7 as CSV, with a summary")
    stages.add_argument("inputs", nargs="+", type=Path, help="cycle-time input JSON files")
    stages.add_argument(
        "--view", type=Path, metavar="DIR", required=True, help="backlog-sync execution view"
    )
    stages.add_argument(
        "--events", type=Path, metavar="FILE", required=True, help="backlog-sync stage events"
    )
    stages.add_argument(
        "--config", type=Path, metavar="FILE", required=True, help="release iteration roots"
    )
    stages.add_argument(
        "--containment",
        type=Path,
        metavar="FILE",
        help="containment table of `contain --table`: adds L6 and L7 per release line",
    )
    output(stages, required=False)
    stages.add_argument(
        "--summary", type=Path, metavar="FILE", help="also write p50/p95 per team and stage"
    )
    stages.add_argument(
        "--specify",
        type=Path,
        metavar="FILE",
        help="also write L2 split into drafting, review and gate spans",
    )
    stages.add_argument(
        "--min-cell",
        type=_min_cell,
        default=srs.MIN_CELL,
        metavar="N",
        help="withhold a summary cell with fewer values (default: %(default)s)",
    )
    activity(stages)
    rel = sub.add_parser("release", help="value shipped by one release, from its planning date")
    rel.add_argument("inputs", nargs="+", type=Path, help="cycle-time input JSON files")
    rel.add_argument(
        "--view", type=Path, metavar="DIR", required=True, help="backlog-sync execution view"
    )
    rel.add_argument(
        "--events", type=Path, metavar="FILE", required=True, help="backlog-sync stage events"
    )
    rel.add_argument(
        "--containment",
        type=Path,
        metavar="FILE",
        required=True,
        help="containment table of `contain --table`",
    )
    rel.add_argument(
        "--config", type=Path, metavar="FILE", required=True, help="release config JSON"
    )
    output(rel, required=False)
    rel.add_argument("--brqs", type=Path, metavar="FILE", help="also write one CSV row per BRQ")
    rel.add_argument(
        "--srs", type=Path, metavar="FILE", help="also write one CSV row per SRS in scope"
    )
    rel.add_argument(
        "--confirmed",
        type=Path,
        metavar="FILE",
        help="table of BRQs that a person checked (brq_id, state), to compare the result with",
    )
    activity(rel)
    # Listed for --help only: main() hands these three to their modules before parsing.
    sub.add_parser(
        "land", help="load ADO, Gerrit, pipeline runs and build logs into the landing store"
    )
    sub.add_parser(
        "normalize",
        help="link landed work items, reviews and builds into one cycle-time input file",
    )
    sub.add_parser("item", help="refresh one work item, trace it and list the links it is missing")
    sub.add_parser(
        "finished", help="list open Tasks whose linked changes are all merged or abandoned"
    )
    contain = sub.add_parser(
        "contain",
        help="fill in an input file's nightlies and tabulate the first release tag per change",
    )
    contain.add_argument("input", type=Path, help="cycle-time input JSON file (left unchanged)")
    contain.add_argument("--store", type=Path, required=True, help="landing store (read only)")
    contain.add_argument("--config", type=Path, required=True, help="containment config JSON")
    contain.add_argument("--table", type=Path, metavar="FILE", help="containment table (TSV)")
    output(contain, required=True)
    return parser


def _with_options_file(argv: list[str]) -> int:
    """Run a command that needs the ``cycle-time-ingest`` extra."""
    try:
        if argv[0] == "land":
            from workflow_automations.cycle_time import landing as command
        elif argv[0] == "normalize":
            from workflow_automations.cycle_time import normalizing as command
        elif argv[0] == "finished":
            from workflow_automations.cycle_time import finished as command
        else:
            from workflow_automations.cycle_time import item as command
    except ImportError as exc:
        print(
            f"cycle-time: {argv[0]} needs the 'cycle-time-ingest' extra: python -m pip install"
            f" 'workflow-automations[cycle-time-ingest]' ({exc})",
            file=sys.stderr,
        )
        return 2
    return command.main(argv)


def _contain(args: argparse.Namespace) -> None:
    config = containment.Config.load(args.config)
    try:
        raw = json.loads(args.input.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise model.InputError(f"{args.input}: not JSON ({exc})") from exc
    if not isinstance(raw, dict):
        raise model.InputError(f"{args.input}: not a JSON object")
    paths = [p.resolve() for p in (args.input, args.output, args.table) if p is not None]
    if len(set(paths)) != len(paths):
        raise model.InputError("the input, -o and --table must be three different files")
    for path in (args.output, args.table):
        if path is not None and path.exists() and not args.overwrite:
            raise FileExistsError(f"{path} exists; pass --overwrite to replace it")
    with LandingStore.open(args.store, readonly=True) as store:
        try:
            result = containment.contain(raw, store, config)
        except model.InputError as exc:
            raise model.InputError(f"{args.input}: {exc}") from exc
    if raw.get("nightlies") is not None:
        print("note: the input's nightlies were replaced", file=sys.stderr)
    for problem in result.problems:
        print(f"warning: {problem}", file=sys.stderr)
    if args.table is not None:
        _write(containment.table_tsv(result.table), args.table, args.overwrite)
    _write(containment.dumps(result.data), args.output, args.overwrite)


def _write(text: str, path: Path | None, overwrite: bool) -> None:
    """Write through a uniquely named sibling temporary file.

    Without ``overwrite`` the file is published with a hard link, which fails if the
    target appeared meanwhile, so an existing file is never replaced. Nothing else in
    the directory is touched.
    """
    if path is None:
        sys.stdout.write(text)
        return
    if path.exists() and not overwrite:
        raise FileExistsError(f"{path} exists; pass --overwrite to replace it")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        if overwrite:
            os.replace(tmp, path)
        else:
            try:
                os.link(tmp, path)
            except FileExistsError as exc:
                raise FileExistsError(f"{path} exists; pass --overwrite to replace it") from exc
    finally:
        tmp.unlink(missing_ok=True)


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    if argv[:1] in (["land"], ["normalize"], ["item"], ["finished"]):
        return _with_options_file(argv)
    args = _parser().parse_args(argv)
    if args.command == "contain":
        try:
            _contain(args)
        except (
            model.InputError,
            containment.ContainmentError,
            LandingError,
            FileExistsError,
            OSError,
        ) as exc:
            print(f"cycle-time: {exc}", file=sys.stderr)
            return 2
        return 0
    try:
        data = model.merge([model.read(p) for p in args.inputs])
        for warning in data.warnings:
            print(f"warning: {warning}", file=sys.stderr)
        if args.command == "srs":
            return _srs(args, data)
        if args.command == "release":
            return _release(args, data)
        if args.command == "trend":
            return _trend(args, data)
        view_notes: list[str] = []
        if args.view is not None:
            attached = execution_view.attach(data, execution_view.read(args.view))
            data = attached.data
            view_notes = execution_view.notes(attached)
        prefix = getattr(args, "decomposition_prefix", model.DECOMPOSITION_PREFIX)
        results = compute(data, prefix)
        if args.command == "spans":
            text = report.spans_csv(results)
        elif args.command == "trace":
            text = perfetto.dumps(results, args.mode)
        else:
            rows = report.summary(results)
            notes = report.task_notes(results) + view_notes
            view_notes = []
            if args.csv:
                text = report.summary_csv(rows)
                for note in notes:  # keep the CSV itself parseable
                    print(note, file=sys.stderr)
            else:
                text = report.summary_markdown(rows)
                text += "".join(f"\n{note}\n" for note in notes)
        for note in view_notes:  # spans and trace: the files themselves stay unchanged
            print(note, file=sys.stderr)
        _write(text, args.output, args.overwrite)
    except (model.InputError, execution_view.ViewError, FileExistsError, OSError) as exc:
        print(f"cycle-time: {exc}", file=sys.stderr)
        return 2
    return 0


def _trend(args: argparse.Namespace, data: model.Input) -> int:
    """The table to ``-o`` (or stdout); with ``--team-key`` the names go to that file only."""
    inputs = {p.resolve() for p in args.inputs}
    named = [p.resolve() for p in (args.output, args.team_key) if p is not None]
    if inputs & set(named) or len(set(named)) != len(named):
        raise FileExistsError("the inputs, -o and --team-key must be different files")
    if args.output is not None and args.output.exists() and not args.overwrite:
        raise FileExistsError(f"{args.output} exists; pass --overwrite to replace it")
    results = compute(data, args.decomposition_prefix)
    flow = trend.compute_trend(
        results, args.period, args.since, args.min_cell, args.by_type, args.with_open
    )
    if args.team_key is not None:
        known = trend.read_team_key(args.team_key)
        keys = trend.extend_team_key(known, flow.teams)
        if keys != known:
            _write(trend.team_key_tsv(keys), args.team_key, overwrite=True)
        flow = trend.with_team_key(flow, keys)
    if args.csv:
        text = trend.trend_csv(flow)
        for note in flow.notes + trend.legend(flow):
            print(note, file=sys.stderr)
    else:
        text = trend.trend_markdown(flow, args.min_cell, args.with_open)
    _write(text, args.output, args.overwrite)
    return 0


def _release(args: argparse.Namespace, data: model.Input) -> int:
    """The report to ``-o`` (or stdout), BRQ and SRS rows to ``--brqs`` and ``--srs``."""
    named = [p.resolve() for p in (args.output, args.brqs, args.srs) if p is not None]
    inputs = {p.resolve() for p in (*args.inputs, args.containment, args.config, args.events)}
    if args.confirmed is not None:
        inputs.add(args.confirmed.resolve())
    view = args.view.resolve()
    if inputs & set(named) or any(p == view or view in p.parents for p in named):
        raise FileExistsError("an output must not overwrite an input")
    if len(set(named)) != len(named):
        raise FileExistsError("-o, --brqs and --srs must name different files")
    for path in (args.output, args.brqs, args.srs):
        if path is not None and path.exists() and not args.overwrite:
            raise FileExistsError(f"{path} exists; pass --overwrite to replace it")
    confirmed = None if args.confirmed is None else release.read_confirmed(args.confirmed)
    result = release.compute_release(
        data,
        execution_view.read(args.view),
        events.read(args.events),
        release.read_config(args.config),
        release_tail.read_table(args.containment),
        release.read_extras(args.containment),
        args.decomposition_prefix,
    )
    if args.brqs is not None:
        _write(release.brqs_csv(result), args.brqs, args.overwrite)
    if args.srs is not None:
        _write(release.srs_csv(result), args.srs, args.overwrite)
    _write(release.markdown(result, confirmed), args.output, args.overwrite)
    return 0


def _srs(args: argparse.Namespace, data: model.Input) -> int:
    """Stages per SRS to ``-o`` (or stdout), the summary to ``--summary``; notes to stderr."""
    named = [p.resolve() for p in (args.output, args.summary, args.specify) if p is not None]
    if args.containment is not None and args.containment.resolve() in named:
        raise FileExistsError("an output must not overwrite the containment table")
    if len(set(named)) != len(named):
        raise FileExistsError("-o, --summary and --specify must name different files")
    for path in (args.output, args.summary, args.specify):
        if path is not None and path.exists() and not args.overwrite:
            raise FileExistsError(f"{path} exists; pass --overwrite to replace it")
    computed = srs.compute_stages(
        data,
        execution_view.read(args.view),
        events.read(args.events),
        srs.read_config(args.config),
        args.decomposition_prefix,
        release_tail.read_table(args.containment) if args.containment is not None else None,
    )
    if args.summary is not None:
        rows = srs.summary(computed, args.min_cell)
        _write(srs.summary_csv(rows), args.summary, args.overwrite)
    if args.specify is not None:
        _write(srs.specify_csv(computed), args.specify, args.overwrite)
    _write(srs.stages_csv(computed), args.output, args.overwrite)
    for note in computed.notes:
        print(note, file=sys.stderr)
    return 0
