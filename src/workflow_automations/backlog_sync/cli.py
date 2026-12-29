"""backlog-sync command line."""

from __future__ import annotations

import argparse
import contextlib
import json
import os
import sys
from dataclasses import replace
from pathlib import Path

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_USAGE = 2
EXIT_FAILED = 3

WARN_ONLY = "--warn-only"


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
    _add_candidate_options(check, mode)
    _add_queue_commands(sub)
    readiness = sub.add_parser(
        "readiness",
        help="report template gaps per item (read-only)",
        description=(
            "Report, per item, the gaps against the template it claims or the default "
            "ready template of its type. Never rewrites an item. With --base, criterion "
            "IDs are compared by uid with an earlier revision of the tree. Also lists, as "
            "advice, each ready SRS that no TestCase tests. Exit 0 when clean, 1 with gaps; "
            "advice never changes the exit code."
        ),
    )
    readiness.add_argument("tree", type=Path, metavar="TREE", help="item tree root")
    readiness.add_argument(
        "--base", type=Path, metavar="BASE", help="the same tree at an earlier revision"
    )
    readiness.add_argument(
        "--open",
        type=Path,
        metavar="OPEN",
        help="the open tree, when TREE is the restricted one: its test case links complete "
        "the no-test-case advice",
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

    export = sub.add_parser(
        "export",
        help="write the open and restricted item trees from a capture set (no ADO access)",
        description=(
            "Resolve the capture set and bind identities as `resolve` does, then write "
            "open/ and restricted/ item trees, coverage.tsv, export.tsv, fields.tsv and, "
            "last, manifest.json into --out. With --policy the classification gate decides "
            "scope, fields, tiers, aliases and held-back items and writes review-queue.tsv "
            "and gate.json. Exit codes as for `resolve`; a refused decision exits 1."
        ),
    )
    export.add_argument("--capture", type=Path, required=True, metavar="FILE")
    export.add_argument("--registry", type=Path, required=True, metavar="FILE")
    export.add_argument("--out", type=Path, required=True, metavar="DIR")
    export.add_argument(
        "--overwrite", action="store_true", help="replace a non-empty --out directory"
    )
    export.add_argument(
        "--policy",
        type=Path,
        metavar="FILE",
        help="policy.yaml for the classification gate (replaces the four tier and edge flags)",
    )
    export.add_argument(
        "--decisions",
        type=Path,
        metavar="FILE",
        help="bound review decisions (TSV: uid, decision, digests, policy_version); needs --policy",
    )
    export.add_argument(
        "--disclosure-field",
        default=None,
        metavar="FIELD",
        help="without --policy: Disclosure field (default: Custom.Disclosure)",
    )
    export.add_argument(
        "--default-tier",
        choices=("open", "restricted"),
        default=None,
        help="without --policy: tier of an item without a Disclosure value (default: restricted)",
    )
    export.add_argument("--likec4-field", default="Custom.LikeC4", metavar="FIELD")
    export.add_argument(
        "--withhold-kind",
        action="append",
        default=[],
        metavar="KIND",
        help="withhold tier-boundary edges of this kind (repeatable)",
    )
    export.add_argument(
        "--withhold-area",
        action="append",
        default=[],
        metavar="PATH",
        help="withhold tier-boundary edges with an endpoint under this area path",
    )
    _add_footer_parser(sub)
    _add_compose_parser(sub)
    _add_execution_parser(sub)
    _add_events_parser(sub)
    _add_intake_parser(sub)
    return parser


def _add_intake_parser(sub: argparse._SubParsersAction) -> None:
    intake = sub.add_parser(
        "intake",
        help="list BRQs in a release iteration without an origin or a goal (no ADO access)",
        description=(
            "Read a capture set and list each Feature whose iteration is in a release "
            "iteration and that lacks an origin date or kind (or has a malformed, future or "
            "unknown one), or that neither links to a goal nor has the serves-no-goal tag "
            "(or has both). Prints ADO IDs, numbers and finding codes only, never a title, "
            "a description or a field value. Advice: exit 0 with findings, 2 for bad input."
        ),
    )
    intake.add_argument("--capture", type=Path, required=True, metavar="FILE")
    intake.add_argument(
        "--config",
        type=Path,
        required=True,
        metavar="FILE",
        help="intake.yaml: release iteration roots, origin fields and kinds, goal link and tag",
    )


def _add_events_parser(sub: argparse._SubParsersAction) -> None:
    events = sub.add_parser(
        "events",
        help="append stage events for cycle time: readiness and gate holds (no ADO access)",
        description=(
            "Append to the internal stage events file (JSON Lines) what no other source "
            "shows: readiness changes replayed from the spec trees commit by commit, and "
            "gate holds from the review queue and decisions file of one export. Run it with "
            "each export. A repeated run adds nothing. Exit 0 on success, 3 on failure (the "
            "file is left as it was)."
        ),
    )
    events.add_argument(
        "--out", type=Path, required=True, metavar="FILE", help="the events file, outside any tree"
    )
    events.add_argument("--open", type=Path, metavar="DIR", help="the open spec tree (in git)")
    events.add_argument(
        "--restricted", type=Path, metavar="DIR", help="the restricted spec tree (in git)"
    )
    events.add_argument("--queue", type=Path, metavar="FILE", help="the export's review-queue.tsv")
    events.add_argument(
        "--decisions", type=Path, metavar="FILE", help="the decisions file given to that export"
    )
    events.add_argument(
        "--at", metavar="TIME", help="the run's time for gate events (default: now, UTC)"
    )


def _add_execution_parser(sub: argparse._SubParsersAction) -> None:
    execution = sub.add_parser(
        "execution",
        help="private execution view and unmapped triage report (no ADO access)",
        description=(
            "Build the internal execution view of the Tasks and Bugs a capture set reaches, "
            "keyed by the uids a previous `resolve` bound (the registry is read, never "
            "written). Writes view.tsv, by_srs.tsv, links.tsv, unmapped.tsv, spec_items.tsv "
            "and, last, "
            "manifest.json into an empty --out directory outside any item tree. Exit 0 when "
            "every unmapped item has a triage owner, 1 when written but some have none, 3 "
            "when nothing was written."
        ),
    )
    execution.add_argument("--capture", type=Path, required=True, metavar="FILE")
    execution.add_argument("--registry", type=Path, required=True, metavar="FILE")
    execution.add_argument(
        "--policy", type=Path, metavar="FILE", help="execution.yaml: field names, triage owners"
    )
    execution.add_argument(
        "--gate-policy",
        type=Path,
        metavar="FILE",
        help="the export's policy.yaml: tiers by the gate's rules (without it every tier is empty)",
    )
    execution.add_argument("--out", type=Path, required=True, metavar="DIR")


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


def _add_candidate_options(
    check: argparse.ArgumentParser, mode: argparse._MutuallyExclusiveGroup
) -> None:
    """BS-013: ``check --candidate`` on the tree the submit queue will produce."""
    mode.add_argument(
        "--candidate",
        action="store_true",
        help=(
            "validate a change applied to the active manifest's pair (open tip, restricted "
            "tip, coverage generation); with it, --coverage is the change's new coverage file"
        ),
    )
    cand = check.add_argument_group("--candidate options")
    cand.add_argument("--state", type=Path, metavar="DIR", help="private state directory")
    cand.add_argument("--open-repo", type=Path, metavar="DIR", help="open staging git repository")
    cand.add_argument(
        "--restricted-repo", type=Path, metavar="DIR", help="restricted staging git repository"
    )
    cand.add_argument("--open-tip", metavar="REV", help="expected open tip (default: active)")
    cand.add_argument(
        "--restricted-tip", metavar="REV", help="expected restricted tip (default: active)"
    )
    cand.add_argument(
        "--generation", type=int, metavar="N", help="expected coverage generation (default: active)"
    )
    cand.add_argument("--open-change", metavar="REV", help="change commit in the open repository")
    cand.add_argument(
        "--restricted-change", metavar="REV", help="change commit in the restricted repository"
    )
    cand.add_argument("--result", type=Path, metavar="FILE", help="write the result JSON here")


def _add_queue_commands(sub: argparse._SubParsersAction) -> None:
    """BS-013: land a candidate result, and keep the private active manifest."""
    land = sub.add_parser(
        "land",
        help="promote a clean, fresh candidate result",
        description=(
            "Re-validate a `check --candidate` result, write its revisions and coverage "
            "generation, then advance the active manifest by compare-and-swap. Exit 1 when "
            "the result is stale or no longer clean."
        ),
    )
    _repo_options(land)
    land.add_argument("--result", type=Path, required=True, metavar="FILE")
    manifest = sub.add_parser("manifest", help="create, show or recover the active manifest")
    actions = manifest.add_subparsers(dest="action", required=True)
    init = actions.add_parser("init", help="start the state at a pair of revisions")
    _repo_options(init)
    init.add_argument("--open-rev", required=True, metavar="REV")
    init.add_argument("--restricted-rev", required=True, metavar="REV")
    init.add_argument("--coverage", type=Path, required=True, metavar="FILE")
    show = actions.add_parser("show", help="print the active manifest")
    show.add_argument("--state", type=Path, required=True, metavar="DIR")
    recover = actions.add_parser(
        "recover", help="discard revisions and generations no manifest names"
    )
    _repo_options(recover)
    rebuild = actions.add_parser(
        "rebuild-bindings",
        help="rebuild bindings.tsv from every generation and every manifest's pair",
    )
    _repo_options(rebuild)


def _repo_options(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--state", type=Path, required=True, metavar="DIR")
    parser.add_argument("--open-repo", type=Path, required=True, metavar="DIR")
    parser.add_argument("--restricted-repo", type=Path, required=True, metavar="DIR")


def _add_compose_parser(sub: argparse._SubParsersAction) -> None:
    compose = sub.add_parser(
        "compose",
        help="effective requirement set of a product and version (read-only)",
        description=(
            "Compute the Requirements a product ships at a version: the platform baseline "
            "filtered by applies_to, minus what applicable overlay SRS override, plus "
            "those overlay SRS; implements: must point at a contract SRS. With "
            "--upstream, list platform SRS that changed since the baseline under an "
            "override, extension or implementation. Exit 0 when clean, 1 with findings "
            "or upstream changes."
        ),
    )
    compose.add_argument(
        "--platform",
        type=Path,
        action="append",
        required=True,
        metavar="DIR",
        help="platform tree at the pinned baseline; repeat for open and restricted",
    )
    compose.add_argument(
        "--overlay",
        type=Path,
        action="append",
        default=[],
        metavar="DIR",
        help="product or closed-part tree; repeatable",
    )
    compose.add_argument("--product", required=True, metavar="NAME", help="e.g. os-a")
    compose.add_argument("--version", required=True, metavar="V", help="e.g. 5.3")
    compose.add_argument(
        "--upstream",
        type=Path,
        action="append",
        default=[],
        metavar="DIR",
        help="platform tree at a later revision, to report changes under overrides",
    )
    compose.add_argument("--out", type=Path, metavar="FILE", help="write the effective set as TSV")
    compose.add_argument("--force", action="store_true", help="overwrite an existing --out")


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
    footer.add_argument(
        WARN_ONLY,
        action="store_true",
        help="for a hook or CI job that must never block a change: print errors as warnings "
        "and exit 0 whatever happens, bad options and unreadable inputs included",
    )
    count = sub.add_parser(
        "footer-count",
        help="count the changes in a git range without a usable TFS: footer",
        description=(
            "Read the commit messages of a git revision range and count the changes that no "
            "TFS: footer links to a work item, missing and malformed footers apart. Merge "
            "commits are left out. A report: exit 0 whatever it counts, 2 when the range "
            "cannot be read. The repository is only read."
        ),
    )
    count.add_argument("range", metavar="RANGE", help="A..B, or one revision for its whole history")
    count.add_argument(
        "--repo", type=Path, default=Path("."), metavar="DIR", help="git repository (default: .)"
    )
    count.add_argument(
        "--list", action="store_true", help="also print the hash of each change not linked"
    )
    count.add_argument("--format", choices=("text", "json"), default="text")


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else argv
    # Looked for before parsing, so that a bad option cannot block either, wherever it
    # stands. argparse takes a prefix for the flag too, but other commands have --w options,
    # so a prefix counts only when `footer` is certainly the command.
    command = next((arg for arg in argv if not arg.startswith("-")), None)
    names = [arg.split("=", 1)[0] for arg in argv]
    prefixed = any(len(name) > 2 and WARN_ONLY.startswith(name) for name in names)
    if (command == "footer" and prefixed) or ("footer" in argv and WARN_ONLY in names):
        return _never_block(argv)
    return _run(argv)


def _never_block(argv: list[str]) -> int:
    """`footer --warn-only`: whatever goes wrong is a warning, and the exit code is 0."""
    for stream in (sys.stdin, sys.stdout, sys.stderr):
        # A message in another encoding is still checked, and printed on any terminal.
        with contextlib.suppress(Exception):
            stream.reconfigure(errors="replace" if stream is sys.stdin else "backslashreplace")
    problem = None
    try:
        _run(argv)
    except SystemExit as exc:  # argparse, which has printed the reason
        if exc.code not in (None, 0):
            problem = "see the message above"
    except Exception as exc:
        problem = f"{type(exc).__name__}: {exc}"
    if problem is not None:
        with contextlib.suppress(Exception):
            print(f"warning: the commit footer was not checked ({problem})", file=sys.stderr)
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.flush()
        except Exception:
            # The reader is gone; Python would flush again at exit and return 120.
            with contextlib.suppress(Exception):
                os.dup2(os.open(os.devnull, os.O_WRONLY), stream.fileno())
    return EXIT_OK


def _run(argv: list[str]) -> int:
    parser = _parser()
    args = parser.parse_args(argv)
    if args.command == "check":
        if args.candidate:
            from workflow_automations.backlog_sync.submit_check import run_check

            return run_check(parser, args)
        return _check(parser, args)
    if args.command == "likec4":
        return _likec4(parser, args)
    if args.command in ("land", "manifest"):
        from workflow_automations.backlog_sync.submit_check import run_queue

        return run_queue(parser, args)
    if args.command == "readiness":
        return _readiness(parser, args)
    if args.command == "resolve":
        return _resolve(args)
    if args.command == "export":
        return _resolve(args, export=True)
    if args.command == "footer":
        return _footer(parser, args)
    if args.command == "footer-count":
        return _footer_count(parser, args)
    if args.command == "compose":
        return _compose(parser, args)
    if args.command == "execution":
        return _execution(args)
    if args.command == "events":
        return _events(args)
    if args.command == "intake":
        return _intake(args)
    parser.error(f"unknown command {args.command}")
    return EXIT_USAGE


def _check(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    from workflow_automations.backlog_sync.check import check_combined, check_open

    candidate_only = [
        name
        for name in (
            "state",
            "open_repo",
            "restricted_repo",
            "open_tip",
            "restricted_tip",
            "generation",
            "open_change",
            "restricted_change",
            "result",
        )
        if getattr(args, name) is not None
    ]
    if candidate_only:
        flag = "--" + candidate_only[0].replace("_", "-")
        parser.error(f"{flag} applies only to --candidate")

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


def _footer(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    from workflow_automations.ado_common.snapshot import SnapshotError
    from workflow_automations.backlog_sync.footer import (
        ERROR,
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
            text = args.message.read_text(
                encoding="utf-8", errors="replace" if args.warn_only else "strict"
            )
    except (OSError, UnicodeDecodeError) as exc:
        parser.error(f"cannot read {args.message}: {exc}")
    if args.warn_only and not text.strip():
        parser.error("the message is empty")  # e.g. the git command before the pipe failed
    lookup = None
    if args.snapshot:
        try:
            lookup = Snapshots.load(args.snapshot)
        except (OSError, SnapshotError, CollectionError) as exc:
            parser.error(str(exc))
    elif not args.warn_only:  # a hook stays silent on a good footer
        print("note: IDs not checked: no --snapshot given", file=sys.stderr)
    if lookup and args.branch and not args.release_iterations and not args.warn_only:
        print("note: release attribution skipped: no --release-iterations given", file=sys.stderr)
    options = Options(
        lookup=lookup,
        release_roots=args.release_iterations,
        branch=args.branch,
        comment_char=args.comment_char,
    )
    comments = check_message(text, options)
    if args.warn_only and has_errors(comments):
        comments = [replace(c, severity="warning") if c.severity == ERROR else c for c in comments]
        print(
            "note: warnings only, the change is not blocked; 'TFS: #<id>' goes in the last "
            "paragraph of the commit message, beside Change-Id",
            file=sys.stderr,
        )
    sys.stdout.write(render(comments, args.format))
    return EXIT_FINDINGS if has_errors(comments) else EXIT_OK


def _footer_count(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    from workflow_automations.backlog_sync.footer_count import (
        CountError,
        count_footers,
        render_count,
    )

    try:
        result = count_footers(args.repo, args.range)
    except CountError as exc:
        parser.error(str(exc))
    sys.stdout.write(render_count(result, args.format, args.list))
    if result.shallow:
        print(
            "note: this is a shallow clone, so changes may be missing from the count; fetch the "
            "whole range first",
            file=sys.stderr,
        )
    return EXIT_OK


def _compose(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    from workflow_automations.backlog_sync.compose import (
        ComposeError,
        check_output_path,
        compose,
        render_tsv,
    )

    roots = args.platform + args.overlay + args.upstream
    for root in roots:
        if not root.is_dir():
            parser.error(f"{root} is not a directory")
    if args.force and args.out is None:
        parser.error("--force applies only to --out")
    if args.out is not None:
        problem = check_output_path(args.out, roots)
        if problem:
            parser.error(problem)  # even with --force: compose never writes its inputs
    if args.out is not None and args.out.exists() and not args.force:
        parser.error(f"{args.out} exists; pass --force to overwrite it")
    try:
        result = compose(args.platform, args.overlay, args.product, args.version, args.upstream)
    except ComposeError as exc:
        parser.error(str(exc))
    for finding in result.findings + result.upstream:
        print(finding, file=sys.stdout)
    if args.out is not None:
        args.out.write_text(render_tsv(result.rows), encoding="utf-8")
    if result.withheld:
        print(
            f"note: {len(result.withheld)} Requirement(s) known only as stubs are not in the "
            f"effective set ({', '.join(result.withheld)}); pass the tree that holds them",
            file=sys.stderr,
        )
    print(
        f"{len(result.rows)} effective requirement(s) for {args.product} {args.version}; "
        f"{len(result.findings)} finding(s), {len(result.upstream)} upstream change(s)",
        file=sys.stderr,
    )
    return EXIT_FINDINGS if result.findings or result.upstream else EXIT_OK


def _readiness(parser: argparse.ArgumentParser, args: argparse.Namespace) -> int:
    from workflow_automations.backlog_sync.templates import UNTESTED_NOTE, readiness, untested

    for root in [args.tree, args.base, args.open]:
        if root is not None and not root.is_dir():
            parser.error(f"{root} is not a directory")
    findings = readiness(args.tree, args.base)
    advice = untested(args.tree, args.open)
    for finding in [*findings, *advice]:
        print(finding, file=sys.stdout)
    count = len(findings)
    print(f"{count} gap{'s' if count != 1 else ''}", file=sys.stderr)
    if advice:
        print(
            f"note: {len(advice)} ready SRS without a test case (advice, not counted as "
            "gaps)" + ("" if args.open is not None else f"; {UNTESTED_NOTE}"),
            file=sys.stderr,
        )
    # Advice (no-test-case) never changes the exit code; only gaps do.
    return EXIT_FINDINGS if findings else EXIT_OK


def _resolve(args: argparse.Namespace, export: bool = False) -> int:
    from workflow_automations.backlog_sync.capture import (
        CaptureError,
        load_manifest,
        run_resolve,
    )
    from workflow_automations.backlog_sync.identity import RegistryError, RegistryStore

    command = "export" if export else "resolve"
    stage = None
    gated: dict = {}
    protected: list[Path] = []
    if export:
        from workflow_automations.backlog_sync.export import ExportOptions, export_stage
        from workflow_automations.backlog_sync.gate import GateError, load_decisions
        from workflow_automations.backlog_sync.model import LINK_KINDS
        from workflow_automations.backlog_sync.policy import PolicyError, load_policy

        unknown = sorted(set(args.withhold_kind) - set(LINK_KINDS))
        if unknown:
            print(f"backlog-sync export: unknown edge kinds {unknown}", file=sys.stderr)
            return EXIT_USAGE
        policy = decisions = None
        if args.policy is not None:
            legacy = [
                flag
                for flag, value in (
                    ("--disclosure-field", args.disclosure_field),
                    ("--default-tier", args.default_tier),
                    ("--withhold-kind", args.withhold_kind),
                    ("--withhold-area", args.withhold_area),
                )
                if value
            ]
            if legacy:
                print(
                    f"backlog-sync export: {', '.join(legacy)} conflict with --policy; "
                    "set them in the policy file",
                    file=sys.stderr,
                )
                return EXIT_USAGE
            try:
                policy = load_policy(args.policy)
                protected += [policy.path, *(t.path for t in policy.tables)]
                if args.decisions is not None:
                    decisions = load_decisions(args.decisions)
                    protected.append(args.decisions)
            except (PolicyError, GateError) as exc:
                print(f"backlog-sync export: {exc}", file=sys.stderr)
                return EXIT_USAGE
        elif args.decisions is not None:
            print("backlog-sync export: --decisions needs --policy", file=sys.stderr)
            return EXIT_USAGE
        options = ExportOptions(
            disclosure_field=args.disclosure_field or "Custom.Disclosure",
            default_tier=args.default_tier or "restricted",
            likec4_field=args.likec4_field,
            withhold_kinds=frozenset(args.withhold_kind),
            withhold_areas=tuple(args.withhold_area),
            policy=policy,
            decisions=decisions,
        )
        inner = export_stage(options)

        def stage(staging, resolution, registry, notes):  # type: ignore[no-untyped-def]
            inner(staging, resolution, registry, notes)
            gate_json = staging / "gate.json"
            if gate_json.exists():
                summary = json.loads(gate_json.read_text(encoding="utf-8"))
                gated.update(summary)

    try:
        manifest = load_manifest(args.capture)
        result = run_resolve(
            manifest,
            RegistryStore(args.registry),
            args.out,
            stage=stage,
            overwrite=bool(getattr(args, "overwrite", False)),
            protected=protected,
        )
    except (CaptureError, RegistryError) as exc:
        print(f"backlog-sync {command}: {exc}", file=sys.stderr)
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
    if gated:
        queue = ", ".join(f"{n} {s}" for s, n in gated.get("queue", {}).items()) or "empty"
        print(f"gate: policy {gated['policy_version']}; review queue {queue}", file=sys.stderr)
        for refusal in gated.get("refused", []):
            print(f"refused decision: {refusal}", file=sys.stdout)
    return EXIT_FINDINGS if result.blocked or gated.get("refused") else EXIT_OK


def _execution(args: argparse.Namespace) -> int:
    from workflow_automations.backlog_sync.capture import CaptureError, load_manifest
    from workflow_automations.backlog_sync.execution import (
        ExecutionError,
        load_policy,
        write_view,
    )
    from workflow_automations.backlog_sync.identity import RegistryError, RegistryStore
    from workflow_automations.backlog_sync.policy import PolicyError
    from workflow_automations.backlog_sync.policy import load_policy as load_gate_policy

    try:
        manifest = load_manifest(args.capture)
        policy = load_policy(args.policy)
        gate_policy = load_gate_policy(args.gate_policy) if args.gate_policy else None
        if not args.registry.exists():
            raise ExecutionError(f"{args.registry} does not exist; run `backlog-sync resolve`")
        registry = RegistryStore(args.registry).load()
        view = write_view(manifest, registry, registry.version, policy, args.out, gate_policy)
    except (CaptureError, RegistryError, ExecutionError, PolicyError) as exc:
        print(f"backlog-sync execution: {exc}", file=sys.stderr)
        return EXIT_FAILED
    for item in view.ownerless:
        print(f"no triage owner: {item.uid} (#{item.ado_id}, {item.status})", file=sys.stdout)
    counts: dict[str, int] = {}
    for item in view.items.values():
        counts[item.status] = counts.get(item.status, 0) + 1
    summary = ", ".join(f"{n} {status}" for status, n in sorted(counts.items())) or "no items"
    print(f"registry version {registry.version}; {summary}", file=sys.stderr)
    return EXIT_FINDINGS if view.ownerless else EXIT_OK


def _events(args: argparse.Namespace) -> int:
    from datetime import UTC, datetime

    from workflow_automations.backlog_sync.events import EventsError, parse_time, run_events

    trees = [(n, p) for n, p in (("open", args.open), ("restricted", args.restricted)) if p]
    try:
        if args.decisions is not None and args.queue is None:
            raise EventsError("--decisions goes with --queue, the review queue of the same export")
        if not trees and args.queue is None:
            raise EventsError("nothing to read: give --open/--restricted, --queue, or both")
        at = parse_time(args.at) if args.at else datetime.now(UTC)
        result = run_events(args.out, trees, args.queue, args.decisions, at)
    except EventsError as exc:
        print(f"backlog-sync events: {exc}", file=sys.stderr)
        return EXIT_FAILED
    counts: dict[str, int] = {}
    for event in result.added:
        counts[event["kind"]] = counts.get(event["kind"], 0) + 1
    added = ", ".join(f"{n} {k}" for k, n in sorted(counts.items())) or "nothing new"
    print(f"events: {added}; {result.total} in the file", file=sys.stderr)
    return EXIT_OK


def _intake(args: argparse.Namespace) -> int:
    from workflow_automations.backlog_sync.capture import CaptureError, load_manifest
    from workflow_automations.backlog_sync.intake import (
        IntakeError,
        intake_report,
        load_config,
        summary,
    )

    try:
        config = load_config(args.config)
        report = intake_report(load_manifest(args.capture), config)
    except (CaptureError, IntakeError) as exc:
        print(f"backlog-sync intake: {exc}", file=sys.stderr)
        return EXIT_USAGE
    for finding in report.findings:
        print(finding, file=sys.stdout)
    for line in summary(report):
        print(line, file=sys.stderr)
    return EXIT_OK
