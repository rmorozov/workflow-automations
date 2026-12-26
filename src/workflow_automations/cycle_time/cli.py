"""cycle-time command line: spans, trace and report from normalized input files, and
nightly and release containment from the landing store and local clones."""

from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
from pathlib import Path

from workflow_automations.cycle_time import containment, execution_view, model, perfetto, report
from workflow_automations.cycle_time.spans import compute
from workflow_automations.cycle_time.store import LandingError, LandingStore


def _prefix(value: str) -> str:
    if not value.strip():
        raise argparse.ArgumentTypeError("must not be empty: it would match every title")
    return value


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cycle-time",
        description="Split work-item cycle time into spans from ADO, Gerrit and CI data (offline).",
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
