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
    _add_footer_parser(sub)
    return parser


def _add_footer_parser(sub: argparse._SubParsersAction) -> None:
    footer = sub.add_parser(
        "footer",
        help="check a commit message's TFS:, Spec-Change: and Compat: trailers",
        description=(
            "Check one commit message, as a commit-msg hook (pass the message file) or a "
            "CI step (pipe 'git log -1 --format=%%B' into '-'). Exit 0 when there are no "
            "errors (advice is printed but does not fail), 1 with errors. Never writes "
            "to ADO."
        ),
    )
    footer.add_argument(
        "message", type=Path, metavar="MESSAGE", help="message file, or - for stdin"
    )
    footer.add_argument(
        "--snapshot",
        type=Path,
        action="append",
        default=[],
        metavar="FILE",
        help="ado_common snapshot to validate IDs against; repeatable, highest System.Rev wins",
    )
    footer.add_argument(
        "--release-iterations",
        action="append",
        default=[],
        metavar="PATH",
        help="root of the release iteration hierarchy, e.g. 'OS\\Releases'; repeatable",
    )
    footer.add_argument(
        "--branch", metavar="NAME", help="target branch; release lines are <product>/<major>.x"
    )
    footer.add_argument("--format", choices=("text", "json"), default="text")
    footer.add_argument(
        "--comment-char", default="#", metavar="C", help="git core.commentChar (default #)"
    )


def main(argv: list[str] | None = None) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "check":
        return _check(parser, args)
    if args.command == "readiness":
        return _readiness(parser, args)
    if args.command == "resolve":
        return _resolve(args)
    if args.command == "footer":
        return _footer(parser, args)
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


def _footer(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    from workflow_automations.ado_common.snapshot import SnapshotError
    from workflow_automations.backlog_sync.footer import (
        CollectionError,
        Options,
        Snapshots,
        check_message,
        has_errors,
        render,
    )

    if args.release_iterations and not args.snapshot:
        parser.error("--release-iterations needs --snapshot FILE")
    try:
        if str(args.message) == "-":
            text = sys.stdin.read()
        else:
            text = args.message.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        parser.error(f"cannot read {args.message}: {exc}")
    lookup = None
    if args.snapshot:
        try:
            lookup = Snapshots.load(args.snapshot)
        except (OSError, SnapshotError, CollectionError) as exc:
            parser.error(str(exc))
    else:
        print("note: IDs not checked: no --snapshot given", file=sys.stderr)
    if lookup is not None and args.branch and not args.release_iterations:
        print("note: release attribution skipped: no --release-iterations given", file=sys.stderr)
    options = Options(
        lookup=lookup,
        release_roots=args.release_iterations,
        branch=args.branch,
        comment_char=args.comment_char,
    )
    comments = check_message(text, options)
    sys.stdout.write(render(comments, args.format))
    return EXIT_FINDINGS if has_errors(comments) else EXIT_OK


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
