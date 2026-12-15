"""backlog-sync command line."""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_USAGE = 2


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
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "check":
        return _check(parser, args)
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
