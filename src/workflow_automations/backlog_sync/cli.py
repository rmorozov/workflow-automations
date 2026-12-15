"""backlog-sync command line."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_USAGE = 2
EXIT_FAILED = 3


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="backlog-sync",
        description="Requirements as code, synced with ADO (offline tools).",
    )
    sub = parser.add_subparsers(dest="command", required=True)
    check = sub.add_parser(
        "check",
        help="validate item trees offline",
        description=(
            "Validate an item tree (--open) or the open and restricted trees together with "
            "the private coverage file (--combined). Exit 0 when clean, 1 with findings."
        ),
    )
    mode = check.add_mutually_exclusive_group(required=True)
    mode.add_argument("--open", type=Path, metavar="OPEN", help="the open tree alone")
    mode.add_argument(
        "--combined",
        type=Path,
        nargs=2,
        metavar=("OPEN", "RESTRICTED"),
        help="both trees as one graph; needs --coverage",
    )
    check.add_argument("--coverage", type=Path, metavar="FILE", help="private coverage.tsv")
    _likec4_parser(sub)

    resolve = sub.add_parser(
        "resolve",
        help="read a capture set and bind identities (no ADO access)",
        description=(
            "Read the snapshots a capture.yaml names, verify their digests, classify every "
            "reached item and edge, bind uids and numbers in the identity registry, and "
            "commit it by compare-and-swap. Writes coverage.tsv, items.tsv, report.json and, "
            "last, manifest.json into an empty --out directory. Exit 0 when publishable, 1 "
            "when written but blocked by unresolved items or edges, 3 when nothing was "
            "written."
        ),
    )
    resolve.add_argument("--capture", type=Path, required=True, metavar="FILE")
    resolve.add_argument("--registry", type=Path, required=True, metavar="FILE")
    resolve.add_argument("--out", type=Path, required=True, metavar="DIR")
    return parser


def _likec4_parser(sub: argparse._SubParsersAction) -> None:
    likec4 = sub.add_parser(
        "likec4",
        help="LikeC4 mapping report and reference checks",
        description=(
            "Report Features mapped to zero or several LikeC4 elements, elements with zero or "
            "several Features, unknown element and view names, and SRS IDL references outside "
            "the allocated elements. Report only: exit 0 unless an input is unreadable (2)."
        ),
    )
    likec4.add_argument(
        "--model", type=Path, required=True, metavar="DUMP", help="likec4 export json output"
    )
    likec4.add_argument("--tree", type=Path, required=True, metavar="DIR", help="an item tree")
    likec4.add_argument("--project", metavar="ID", help="project id in a multi-project dump")
    likec4.add_argument(
        "--tier",
        choices=("open", "restricted"),
        default="open",
        help="the tier of the tree; full items of another tier are reported and left out, "
        "and block --write-indexes (default: open)",
    )
    likec4.add_argument(
        "--idl-key",
        default="idl",
        metavar="KEY",
        help="element metadata key listing the IDLs it implements (default: idl)",
    )
    likec4.add_argument(
        "--element-kinds",
        metavar="KIND[,KIND]",
        help="report unmapped or multiply mapped elements only of these kinds (default: all)",
    )
    indexes = likec4.add_mutually_exclusive_group()
    indexes.add_argument(
        "--write-indexes",
        action="store_true",
        help="write the generated spec/elements/<fqn>.md indexes into the tree",
    )
    indexes.add_argument(
        "--check-indexes",
        action="store_true",
        help="report generated indexes that are missing, stale or extra",
    )


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "check":
        return _check(parser, args)
    if args.command == "likec4":
        return _likec4(parser, args)
    if args.command == "resolve":
        return _resolve(args)
    parser.error(f"unknown command {args.command}")
    return EXIT_USAGE


def _check(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    from workflow_automations.backlog_sync.check import check_combined, check_open

    if args.open is not None:
        if args.coverage is not None:
            parser.error("--coverage applies only to --combined")
        roots = [args.open]
    else:
        if args.coverage is None:
            parser.error("--combined needs --coverage FILE")
        roots = list(args.combined)
    for root in roots:
        if not root.is_dir():
            parser.error(f"{root} is not a directory")
    if args.open is not None:
        findings = check_open(args.open)
    else:
        findings = check_combined(args.combined[0], args.combined[1], args.coverage)
    for finding in findings:
        print(finding, file=sys.stdout)
    count = len(findings)
    print(f"{count} finding{'s' if count != 1 else ''}", file=sys.stderr)
    return EXIT_FINDINGS if findings else EXIT_OK


def _likec4(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    from workflow_automations.backlog_sync.likec4 import (
        LikeC4Error,
        load_model,
        report,
        sync_indexes,
    )

    if not args.tree.is_dir():
        parser.error(f"{args.tree} is not a directory")
    kinds = None
    if args.element_kinds is not None:
        kinds = [k.strip() for k in args.element_kinds.split(",") if k.strip()]
        if not kinds:
            parser.error("--element-kinds needs at least one kind")
    try:
        model = load_model(args.model, args.project, args.idl_key)
        result = report(args.tree, model, kinds, args.tier)
    except (LikeC4Error, OSError) as exc:
        print(f"backlog-sync likec4: {exc}", file=sys.stderr)
        return EXIT_USAGE
    findings = list(result.findings)
    for finding in findings:
        print(finding, file=sys.stdout)
    if args.write_indexes or args.check_indexes:
        try:
            index_findings = sync_indexes(args.tree, result, write=args.write_indexes)
        except (LikeC4Error, OSError) as exc:
            print(f"backlog-sync likec4: indexes: {exc}", file=sys.stderr)
            return EXIT_USAGE
        for finding in index_findings:
            print(finding, file=sys.stdout)
        findings.extend(index_findings)
    count = len(findings)
    print(f"{count} finding{'s' if count != 1 else ''}", file=sys.stderr)
    if result.tree_findings:
        print(
            f"note: {result.tree_findings} file-level check finding(s) in the tree (parse, "
            "schema, duplicate uid or number); items that fail to parse are missing from "
            "this report (run backlog-sync check for every rule)",
            file=sys.stderr,
        )
    return EXIT_OK


def _resolve(args: argparse.Namespace) -> int:
    from workflow_automations.backlog_sync.capture import (
        CaptureError,
        load_manifest,
        run_resolve,
    )
    from workflow_automations.backlog_sync.identity import RegistryError, RegistryStore

    try:
        manifest = load_manifest(args.capture)
        result = run_resolve(manifest, RegistryStore(args.registry), args.out)
    except (CaptureError, RegistryError) as exc:
        print(f"backlog-sync resolve: {exc}", file=sys.stderr)
        return EXIT_FAILED
    for note in result.notes:
        print(note, file=sys.stderr)
    for block in result.resolution.blocks:
        print(f"publication block: {block}", file=sys.stdout)
    print(
        f"registry version {result.registry_version}; "
        f"{len(result.resolution.items)} items, {len(result.resolution.edges)} edges",
        file=sys.stderr,
    )
    return EXIT_FINDINGS if result.blocked else EXIT_OK
