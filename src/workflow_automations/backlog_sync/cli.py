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
    readiness = sub.add_parser(
        "readiness",
        help="report template gaps per item (read-only)",
        description=(
            "Report, per item, the gaps against the template it claims or the default "
            "ready template of its type. Never rewrites an item. With --base, criterion "
            "IDs are compared by uid with an earlier revision of the tree. Exit 0 when "
            "clean, 1 with gaps."
        ),
    )
    readiness.add_argument("tree", type=Path, metavar="TREE", help="item tree root")
    readiness.add_argument(
        "--base", type=Path, metavar="BASE", help="the same tree at an earlier revision"
    )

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


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "check":
        return _check(parser, args)
    if args.command == "readiness":
        return _readiness(parser, args)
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


def _readiness(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    from workflow_automations.backlog_sync.templates import readiness

    for root in [args.tree] + ([args.base] if args.base is not None else []):
        if not root.is_dir():
            parser.error(f"{root} is not a directory")
    findings = readiness(args.tree, args.base)
    for finding in findings:
        print(finding, file=sys.stdout)
    count = len(findings)
    print(f"{count} gap{'s' if count != 1 else ''}", file=sys.stderr)
    return EXIT_FINDINGS if findings else EXIT_OK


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
