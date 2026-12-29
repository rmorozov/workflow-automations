"""Command line of ado-context. Exit codes: 0 every requested item has a file, 1 ADO could
not be read, 2 wrong input or a file that may not be replaced, 3 some requested item was
refused (the others are written)."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

from workflow_automations.ado_common import options
from workflow_automations.ado_common.snapshot import (
    RawSnapshot,
    SnapshotError,
    load_snapshot,
    save_snapshot,
)

EXTRA = "ado-context"


def build_parser() -> argparse.ArgumentParser:
    parser = options.new_parser(
        prog="ado-context",
        description=(
            "Write an ADO Bug or Task and the requirements behind it as Markdown files for review. "
            "Reads ADO (or a saved snapshot), never writes to it."
        ),
    )
    parser.add_argument("ids", nargs="*", type=int, metavar="ID", help="IDs of Bugs and Tasks")
    parser.add_argument("--out", metavar="DIR", help="bundle directory, such as a checkout")
    parser.add_argument("--ado-url", metavar="URL", help="collection URL to read from")
    parser.add_argument("--cert-dir", metavar="DIR", help="extra CA certificates (.pem, .crt)")
    parser.add_argument("--snapshot", metavar="FILE", help="read this snapshot instead of ADO")
    parser.add_argument(
        "--save-snapshot", metavar="FILE", help="also save what was read (raw, private)"
    )
    parser.add_argument(
        "--policy", metavar="FILE", help="backlog-sync policy.yaml: scope, tiers, rules, aliases"
    )
    parser.add_argument(
        "--bug-field",
        action="append",
        default=[],
        metavar="SECTION=FIELD",
        help="fill a Bug section from this ADO field; replaces the section's default fields",
    )
    parser.add_argument(
        "--task-field",
        action="append",
        default=[],
        metavar="SECTION=FIELD",
        help="fill a Task section (description, done) from this ADO field, in the same way",
    )
    parser.add_argument(
        "--section-label",
        action="append",
        default=[],
        metavar="SECTION=TEXT",
        help="also start this section at a line labelled TEXT in a Bug's report or, for"
        " description and done, in a Task's description",
    )
    parser.add_argument(
        "--report", metavar="FILE", help="write the run as JSON (private, outside --out)"
    )
    parser.add_argument(
        "--overwrite", action="store_true", help="replace changed bundle files and a saved snapshot"
    )
    options.add_options_file(parser)
    return parser


def _pairs(parser, option: str, values: list[str], sections) -> dict[str, tuple[str, ...]]:
    out: dict[str, tuple[str, ...]] = {}
    for value in values:
        section, equals, text = value.partition("=")
        section, text = section.strip(), text.strip()
        if not equals or not text or section not in sections:
            parser.error(f"{option} {value!r}: expected SECTION=..., with {', '.join(sections)}")
        out[section] = (*out.get(section, ()), text)
    return out


def _check_files(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Private files stay out of the bundle, and no output replaces an input."""
    out = Path(args.out).resolve()
    if out.exists() and not out.is_dir():
        parser.error(f"--out {args.out} is not a directory")
    inputs: set[Path] = set()
    for flag, name in (("--snapshot", args.snapshot), ("--policy", args.policy)):
        if name:
            inputs.add(Path(name).resolve())
            _check_private(parser, flag, name, out)
    if args.options:
        inputs.add(Path(args.options).resolve())
    for flag, name in (("--save-snapshot", args.save_snapshot), ("--report", args.report)):
        if not name:
            continue
        path = Path(name).resolve()
        _check_private(parser, flag, name, out)
        if path in inputs:
            parser.error(f"{flag} {name} is also another file of this run")
        if not path.parent.is_dir():
            parser.error(f"{flag} {name}: its directory does not exist")
        replace = args.overwrite or (flag == "--report" and _is_report(path))
        if path.is_dir() or (path.exists() and not replace):
            parser.error(f"{flag} {name} exists; pass --overwrite to replace a file")
        inputs.add(path)


def _check_private(parser: argparse.ArgumentParser, flag: str, name: str, out: Path) -> None:
    paths = (Path(name).resolve(), Path(os.path.abspath(name)))
    if any(path.is_relative_to(out) for path in paths):
        parser.error(f"{flag} {name} is private and must not be inside --out")


def _is_report(path: Path) -> bool:
    """An earlier ``--report``, which the next run replaces."""
    try:
        found = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    return isinstance(found, dict) and set(found) == {"files", "refused", "notes"}


def _read(parser: argparse.ArgumentParser, args: argparse.Namespace) -> RawSnapshot | None:
    """The snapshot to build from; None when ADO could not be read."""
    if args.snapshot:
        try:
            return load_snapshot(Path(args.snapshot))
        except (OSError, SnapshotError) as exc:
            parser.error(f"--snapshot: {exc}")
    from workflow_automations.ado_context import fetch

    try:
        import azure.devops.v7_0.work_item_tracking.models  # noqa: F401
        import certifi  # noqa: F401
        import requests_kerberos  # noqa: F401
    except ImportError as exc:
        parser.error(
            f"reading ADO needs the '{EXTRA}' extra: "
            f"python -m pip install 'workflow-automations[{EXTRA}]' ({exc})"
        )
    try:
        with fetch.connected(args.ado_url, args.cert_dir) as client:
            return fetch.fetch(client, args.ids, args.ado_url)
    except Exception as exc:  # the SDK, requests and Kerberos share no base class
        print(f"ado-context: cannot read ADO: {type(exc).__name__}: {exc}", file=sys.stderr)
        return None


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args, command = options.parse(parser, argv)
    written = options.write_options(command, parser, args, "ado-context options")
    if written is not None:
        print(f"Wrote {written}")
        return 0
    options.require(parser, args, ("--out",))
    args.ids = list(dict.fromkeys(args.ids))
    if not args.ids or min(args.ids) < 1:
        parser.error("give at least one Bug or Task ID, as a positive number")
    if bool(args.ado_url) == bool(args.snapshot):
        parser.error("give one of --ado-url and --snapshot")
    if args.snapshot and args.save_snapshot:
        parser.error("--save-snapshot goes with --ado-url")
    _check_files(parser, args)
    try:
        from workflow_automations.ado_context import bundle as b
        from workflow_automations.ado_context.sections import LABELS, TASK_LABELS, label_index
        from workflow_automations.backlog_sync.policy import PolicyError, load_policy
    except ModuleNotFoundError as exc:
        parser.error(
            f"needs the '{EXTRA}' extra: "
            f"python -m pip install 'workflow-automations[{EXTRA}]' ({exc})"
        )
    try:
        b.check_directories(Path(args.out))
    except b.BundleError as exc:
        parser.error(str(exc))
    fields = {
        **b.BUG_FIELDS,
        **_pairs(parser, "--bug-field", args.bug_field, tuple(b.BUG_SECTIONS)),
    }
    task_fields = {
        **b.TASK_FIELDS,
        **_pairs(parser, "--task-field", args.task_field, tuple(b.TASK_SECTIONS)),
    }
    for option, chosen in (("--bug-field", fields), ("--task-field", task_fields)):
        for name in (n for names in chosen.values() for n in names):
            if name.casefold() in b.PRIVATE_FIELDS:
                parser.error(f"{option}: {name} names people or holds comments")
    known = {**LABELS, **TASK_LABELS}
    extra = _pairs(parser, "--section-label", args.section_label, tuple(known))
    labels, task_labels = (
        {section: (*names, *extra.get(section, ())) for section, names in usual.items()}
        for usual in (LABELS, TASK_LABELS)
    )
    try:
        label_index(labels)
        label_index(task_labels)
    except ValueError as exc:
        parser.error(f"--section-label: {exc}")
    kinds = b.layouts(fields, labels, task_fields, task_labels)
    try:
        policy = load_policy(Path(args.policy)) if args.policy else None
    except PolicyError as exc:
        parser.error(f"--policy: {exc}")
    outputs = {Path(p).resolve() for p in (args.save_snapshot, args.report) if p}
    for table in policy.tables if policy else ():
        _check_private(parser, "alias table", str(table.path), Path(args.out).resolve())
        if table.path.resolve() in outputs:
            parser.error(f"alias table {table.path} is also an output of this run")

    snapshot = _read(parser, args)
    if snapshot is None:
        return 1
    try:
        if args.save_snapshot:
            save_snapshot(snapshot, Path(args.save_snapshot), overwrite=args.overwrite)
        result = b.Builder(snapshot, policy, kinds).build(args.ids)
        b.plan(result, Path(args.out), overwrite=args.overwrite)
        if args.report:
            text = json.dumps(b.report(result), indent=2, ensure_ascii=False) + "\n"
            Path(args.report).write_text(text, encoding="utf-8")
        b.write(result, Path(args.out))
    except (b.BundleError, OSError, SnapshotError) as exc:
        print(f"ado-context: {exc}", file=sys.stderr)
        return 2

    for file in result.files:
        print(f"{file.result}: {file.path}")
        if file.review:
            print(f"  look at: {', '.join(file.review)}", file=sys.stderr)
    for note in dict.fromkeys(result.notes):
        print(f"note: {note}", file=sys.stderr)
    for ado_id, why in result.refused.items():
        print(f"refused: {ado_id}: {why}", file=sys.stderr)
    if policy is None:
        print(
            "note: no --policy, so nothing was hidden as restricted; the reviewer decides",
            file=sys.stderr,
        )
    return 3 if result.refused else 0
