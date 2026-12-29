"""``cycle-time normalize``: turn the landing store into one cycle-time input file.

The command around ``normalize.normalize``: it checks the settings, picks the data end
(``as_of``), reads the pseudonym salt, checks that the result loads as an input file and
writes it. It works offline and only reads the store.

Options can come from an options file, as for ``land``, so this module needs ConfigArgParse
(the ``cycle-time-ingest`` extra) and has its own parser. An option that both commands take
has the same name and meaning in both. See docs/specs/cycle-time.md#normalize-command.
"""

from __future__ import annotations

import argparse
import os
import re
import secrets
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from ..ado_common import options
from . import model
from .cli import _write
from .ingest import ado, gerrit, logs, pipelines
from .landing import (
    SettingsError,
    listed,
    parse_definitions,
    parse_time_option,
    read_json_object,
    read_log_rules,
)
from .normalize import (
    DEFAULT_JOIN_WINDOW,
    DEFAULT_REUSE_GAP,
    DEFAULT_SPEC_TYPES,
    DEFAULT_WORK_ITEM_TYPES,
    Normalized,
    Pseudonyms,
    dumps,
    normalize,
)
from .store import LandingError, LandingStore, utc_stamp

SALT_BYTES = 32
# Sources that landed further apart than this don't describe the same moment.
STALE = timedelta(days=1)
_SOURCES = {
    ado.SOURCE: "work items",
    gerrit.SOURCE: "Gerrit changes",
    pipelines.SOURCE: "pipeline runs",
}
# Problems that quote a Gerrit message or a commit footer, which can name a person.
_QUOTES_PEOPLE = re.compile(r"^change \d+.*?( skipped: |: TFS footer, )")
# From the first quote to the last: quotes in the text itself make pairing them unsafe.
_QUOTED = re.compile(r"['\"].*['\"]", re.DOTALL)


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--store", type=Path, metavar="FILE", help="landing store, only read (required)"
    )
    parser.add_argument(
        "-o", "--output", type=Path, metavar="FILE", help="input file to write (required)"
    )
    parser.add_argument(
        "--salt-file",
        type=Path,
        metavar="FILE",
        help="secret that turns Gerrit accounts into pseudonyms; keep it beside the store and"
        " use the same one every time (required)",
    )
    parser.add_argument("--create-salt", action="store_true", help="make a new random --salt-file")
    parser.add_argument(
        "--as-of",
        metavar="TIME",
        help="end of the data, ISO 8601 with a zone; what was landed later is not read"
        " (default: the last landing)",
    )
    parser.add_argument(
        "--definition",
        action="append",
        metavar="ID=KIND",
        help="pipeline definition, by ID or name, and its kind:"
        f" {', '.join(pipelines.KINDS)} (repeatable); only review builds are kept",
    )
    parser.add_argument(
        "--log-rules",
        type=Path,
        metavar="FILE",
        help="JSON file with the log rules; without it builds keep the pipeline's times",
    )
    parser.add_argument(
        "--label-rules",
        type=Path,
        metavar="FILE",
        help="JSON file with the CI label rules, copied to the output's labels",
    )
    parser.add_argument(
        "--topic-key",
        action="append",
        metavar="NAME",
        help="build parameter that names the topic (repeatable, first match wins; default: topic)",
    )
    parser.add_argument(
        "--ci-account",
        action="append",
        type=int,
        metavar="ID",
        help="Gerrit account ID whose comments are CI comments (repeatable)",
    )
    parser.add_argument(
        "--reuse-gap-days",
        type=int,
        default=DEFAULT_REUSE_GAP.days,
        metavar="N",
        help="a topic string used again after more days than this is a new topic"
        " (default: %(default)s)",
    )
    parser.add_argument(
        "--join-window-minutes",
        type=int,
        default=int(DEFAULT_JOIN_WINDOW.total_seconds() // 60),
        metavar="N",
        help="a CI comment without a build ID belongs to a build that finished at most this"
        " long before (default: %(default)s)",
    )
    parser.add_argument(
        "--spec-items",
        type=Path,
        metavar="FILE",
        help="backlog-sync's spec_items.tsv: gives each SRS its uid",
    )
    parser.add_argument(
        "--spec-repo",
        action="append",
        metavar="NAME",
        help="Gerrit repo that holds specifications, not code (repeatable)",
    )
    for name, default, what in (
        ("work-item-type", DEFAULT_WORK_ITEM_TYPES, "whose cycle is traced"),
        ("spec-type", DEFAULT_SPEC_TYPES, "that is a requirement or a scope item"),
        ("goal-type", (), "that is a release goal"),
    ):
        shown = f"default: {', '.join(default)}" if default else "default: none"
        parser.add_argument(
            f"--{name}",
            action="append",
            metavar="TYPE",
            help=f"ADO work item type {what} (repeatable; {shown})",
        )
    parser.add_argument(
        "--team-field",
        default=ado.DEFAULT_TEAM_FIELD,
        metavar="FIELD",
        help="landed ADO field that names the team (default: %(default)s)",
    )
    parser.add_argument(
        "--rank-field",
        default=ado.DEFAULT_RANK_FIELD,
        metavar="FIELD",
        help="landed ADO field with the steering rank (default: %(default)s)",
    )
    parser.add_argument("--origin-date-field", metavar="FIELD", help="landed BRQ origin date field")
    parser.add_argument("--origin-kind-field", metavar="FIELD", help="landed BRQ origin kind field")
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="replace an existing output file, or the --write-options file",
    )


@dataclass(frozen=True)
class Settings:
    """Checked options, apart from the salt, which is read (or made) last."""

    as_of: datetime | None
    definitions: pipelines.DefinitionMap
    rules: logs.LogRules | None
    labels: dict[str, Any] | None
    spec_uids: dict[int, str]
    fields: ado.AdoFields


def settings_from(args: argparse.Namespace) -> Settings:
    """Check the options and read the local input files, before the store is opened."""
    if args.reuse_gap_days < 0 or args.join_window_minutes < 0:
        raise SettingsError("--reuse-gap-days and --join-window-minutes must not be negative")
    fields = ado.AdoFields(
        team=args.team_field,
        rank=args.rank_field,
        origin_date=args.origin_date_field,
        origin_kind=args.origin_kind_field,
    )
    fields.requested()  # refuses identity fields
    labels = None
    if args.label_rules is not None:
        labels = read_json_object(args.label_rules, "--label-rules")
        if not (labels.get("mandatory") or labels.get("extra")):
            raise SettingsError(f"--label-rules {args.label_rules} has no mandatory or extra rules")
    return Settings(
        as_of=parse_time_option(args.as_of, "--as-of") if args.as_of else None,
        definitions=parse_definitions(args.definition or []),
        rules=read_log_rules(args.log_rules) if args.log_rules else None,
        labels=labels,
        spec_uids=ado.read_spec_items(args.spec_items) if args.spec_items else {},
        fields=fields,
    )


def _without_people(problem: str) -> str:
    """The problem with the landed text it quotes left out; the change number stays."""
    match = _QUOTES_PEOPLE.match(problem)
    if match is None:
        return problem
    return problem[: match.end()] + _QUOTED.sub("(text left out)", problem[match.end() :])


def _inputs(args: argparse.Namespace) -> dict[str, Path]:
    names = ("store", "salt_file", "log_rules", "label_rules", "spec_items", options.OPTIONS_DEST)
    given = {name: getattr(args, name) for name in names if getattr(args, name)}
    paths = {f"--{name.replace('_', '-')}": Path(path) for name, path in given.items()}
    if args.store:  # SQLite's own files beside the store
        paths |= {f"--store{end}": Path(f"{args.store}{end}") for end in ("-wal", "-shm")}
    return paths


def _refuse_input(target: Path, option: str, args: argparse.Namespace) -> None:
    for name, path in _inputs(args).items():
        if path.resolve() == target.resolve():
            raise SettingsError(f"{option} would replace the {name} file")


def _check_paths(args: argparse.Namespace) -> None:
    _refuse_input(args.output, "--output", args)
    if args.output.is_dir():
        raise SettingsError(f"{args.output} is a directory")
    if args.output.exists() and not args.overwrite:
        raise SettingsError(f"{args.output} exists; pass --overwrite to replace it")
    if not args.output.parent.is_dir():
        raise SettingsError(f"{args.output.parent} is not a directory")
    if args.create_salt and args.salt_file.exists():
        raise SettingsError(f"--create-salt: {args.salt_file} exists; leave --create-salt out")
    if not args.create_salt and not args.salt_file.is_file():
        raise SettingsError(
            f"--salt-file {args.salt_file} does not exist; --create-salt makes a new one,"
            " which gives everyone new pseudonyms"
        )


def _write_with_salt(text: str, args: argparse.Namespace, new_salt: bytes | None) -> None:
    """Write the output, and before it a new salt, which goes away if the output fails."""
    if new_salt is None:
        _write(text, args.output, args.overwrite)
        return
    # Exclusive, and readable by its owner only.
    handle = os.open(args.salt_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    try:
        with os.fdopen(handle, "wb") as out:
            out.write(new_salt + b"\n")
        _write(text, args.output, args.overwrite)
    except BaseException:
        args.salt_file.unlink(missing_ok=True)
        raise
    print(f"created {args.salt_file}", file=sys.stderr)


def check_gate(settings: Settings) -> None:
    kinds = {*settings.definitions.by_id.values(), *settings.definitions.by_name.values()}
    if pipelines.GATE_KIND not in kinds:
        raise SettingsError(
            "pipeline runs are landed, but no --definition of normalize is of kind review,"
            " so no build would be linked"
        )


def topic_keys(args: argparse.Namespace) -> tuple[str, ...]:
    return tuple(args.topic_key or ("topic",))


def reuse_gap(args: argparse.Namespace) -> timedelta:
    return timedelta(days=args.reuse_gap_days)


def data_end(store: LandingStore, settings: Settings) -> tuple[str, list[str]]:
    """The cutoff, and warnings about sources that don't reach it."""
    seen = store.last_landed()
    if not seen:
        raise SettingsError(f"{store.path} holds nothing yet from cycle-time land; run it first")
    if settings.as_of is None:
        cutoff = max(seen.values())
    else:
        cutoff = utc_stamp(settings.as_of)
        first = min(run.started_at for run in store.runs())
        if cutoff < first:
            raise SettingsError(
                f"--as-of {cutoff} is before the first landing at {first}, so nothing had been"
                " landed by then; leave --as-of out to read everything in the store"
            )
        seen = store.last_landed(cutoff)
    if pipelines.SOURCE in seen:
        check_gate(settings)
    warnings = []
    sources = _SOURCES if settings.rules is None else {**_SOURCES, logs.SOURCE: "build logs"}
    for source, name in sources.items():
        if source not in seen:
            warnings.append(f"no {name} were landed by {cutoff}")
        elif datetime.fromisoformat(cutoff) - datetime.fromisoformat(seen[source]) > STALE:
            warnings.append(
                f"{name} last landed at {seen[source]}, but the data end is {cutoff}; what"
                " happened between is missing and open work looks idle"
            )
    warnings += _unlanded_fields(store, settings.fields, cutoff)
    return cutoff, warnings


def _unlanded_fields(store: LandingStore, fields: ado.AdoFields, cutoff: str) -> list[str]:
    """Configured fields that the last work item landing didn't ask ADO for."""
    runs = [r for r in store.runs(ado.SOURCE) if r.started_at <= cutoff]
    if not runs:
        return []
    landed = {str(name).casefold() for name in runs[-1].params.get("fields") or []}
    wanted = {
        "--team-field": fields.team,
        "--rank-field": fields.rank,
        "--origin-date-field": fields.origin_date,
        "--origin-kind-field": fields.origin_kind,
    }
    return [
        f"{option} {name} was not fetched by the last work item landing; land it with the same"
        " option"
        for option, name in wanted.items()
        if name and name.casefold() not in landed
    ]


def run(
    args: argparse.Namespace, settings: Settings, store: LandingStore, salt: bytes
) -> tuple[Normalized, list[str]]:
    """Normalize and check that the result loads; also returns the warnings."""
    # A landing that commits after this is stamped later than the cutoff, so it is not read.
    cutoff, warnings = data_end(store, settings)
    result = normalize(
        store,
        as_of=cutoff,
        work_items=(),
        pseudonyms=Pseudonyms(salt),
        definitions=settings.definitions,
        rules=settings.rules,
        topic_keys=topic_keys(args),
        reuse_gap=reuse_gap(args),
        join_window=timedelta(minutes=args.join_window_minutes),
        ci_accounts=args.ci_account or (),
        ado_fields=settings.fields,
        work_item_types=args.work_item_type or DEFAULT_WORK_ITEM_TYPES,
        spec_types=args.spec_type or DEFAULT_SPEC_TYPES,
        goal_types=args.goal_type or (),
        spec_uids=settings.spec_uids,
        spec_repos=args.spec_repo or (),
    )
    if settings.labels is not None:
        result.data["labels"] = settings.labels
    model.load(result.data)  # never write a file the other commands would refuse
    repos = {change["repo"] for topic in result.data["topics"] for change in topic["changes"]}
    warnings += [
        f"--spec-repo {name}: no landed change is in it"
        for name in args.spec_repo or ()
        if name not in repos
    ]
    problems = [_without_people(problem) for problem in result.problems]
    return result, warnings + problems + _unlanded_items(result)


def _unlanded_items(result: Normalized) -> list[str]:
    data = result.data
    known = {item["id"] for key in ("work_items", "spec_items") for item in data.get(key, ())}
    linked = {wi_id for topic in data["topics"] for wi_id in topic["wi_ids"]}
    missing = sorted(linked - known - set(result.removed))
    if not missing:
        return []
    return [f"work items that reviews link but that are not in the output: {listed(missing)}"]


def summary(result: Normalized) -> list[str]:
    """What is linked to what, one line per kind of record."""
    data = result.data
    topics = [t for t in data["topics"] if t.get("role") != "spec"]
    items = {item["id"] for item in data["work_items"]}
    reviewed = {w for t in topics for w in t["wi_ids"]}
    built = {w for t in topics if t["builds"] for w in t["wi_ids"]}
    changes = sum(len(t["changes"]) for t in topics)
    unlinked = sum(1 for t in topics if not t["wi_ids"])
    lines = [
        f"data end: {data['as_of']}",
        f"work items: {len(items)}, {len(items & reviewed)} with a review,"
        f" {len(items & built)} with a build",
        f"topics: {len(topics)} with {changes} changes, {unlinked} link no work item",
        f"builds: {sum(len(t['builds']) for t in topics)}",
    ]
    if result.removed:
        lines.insert(2, f"Removed work items, left out: {len(result.removed)}")
    if data.get("spec_items"):
        specs = len(data["topics"]) - len(topics)
        lines.append(f"spec items: {len(data['spec_items'])}, spec topics: {specs}")
    return lines


def _parser() -> argparse.ArgumentParser:
    root = options.new_parser(prog="cycle-time")
    commands = root.add_subparsers(dest="command", required=True)
    parser = commands.add_parser(
        "normalize",
        help="link landed work items, reviews and builds into one cycle-time input file",
        description="Link the landed work items, Gerrit changes and builds into one cycle-time"
        " input file for the other commands. Works offline and only reads the store. Whatever"
        " could not be linked is reported on stderr.",
        allow_abbrev=False,
    )
    add_arguments(parser)
    options.add_options_file(parser)
    return root


def main(argv: Sequence[str]) -> int:
    root = _parser()
    args, command = options.parse(root, argv)
    try:
        if args.write_options:
            target = Path(args.write_options)
            _refuse_input(target, "--write-options", args)
            if args.output and args.output.resolve() == target.resolve():
                raise SettingsError("--write-options and --output name the same file")
            args.create_salt = False  # a one-time step, not a setting to keep
            title = "cycle-time normalize options"
            print(f"Wrote {options.write_options(command, root, args, title)}")
            return 0
        options.require(root, args, ["--store", "--output", "--salt-file"])
        _check_paths(args)
        settings = settings_from(args)
        new_salt = secrets.token_hex(SALT_BYTES).encode() if args.create_salt else None
        # An editor's last newline is not part of the salt.
        salt = new_salt or args.salt_file.read_bytes().strip()
        with LandingStore.open(args.store, readonly=True) as store:
            result, warnings = run(args, settings, store, salt)
        _write_with_salt(dumps(result.data), args, new_salt)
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
    for warning in warnings:
        print(f"warning: {warning}", file=sys.stderr)
    for line in summary(result):
        print(line)
    return 0
