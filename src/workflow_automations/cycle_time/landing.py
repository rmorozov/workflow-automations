"""``cycle-time land``: load ADO, Gerrit, pipeline runs and build logs into the landing store.

One options file (``ado_common.options``) says where everything is. Each source is
fetched by its adapter in ``ingest/`` and landed as its own run, one after another, so a
source that fails leaves the others landed and is named in the summary (exit code 1).
Settings are checked before the first request; a bad one stops the command (exit code 2).

A source runs when its settings are given:

- ``work-items``: ``--ado-url`` and an ID file, a saved query or a ``spec_items.tsv``;
- ``gerrit``: ``--gerrit-url``;
- ``pipelines``: ``--ado-url`` and ``--pipelines-project``;
- ``logs``: ``--share-root``, ``--log-rules`` and ``--definition``. It walks the runs
  that are in the store, so runs landed earlier are walked even when ADO is down today.

This module needs the ``cycle-time-ingest`` extra: ConfigArgParse for the options file,
and the ADO SDK and requests-kerberos, which are imported only when a source connects.
See docs/specs/cycle-time.md#landing-command.
"""

from __future__ import annotations

import argparse
import json
import re
import ssl
import sys
import urllib.parse
from collections.abc import Callable, Iterator, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from ..ado_common import options, session
from .ingest import ado, gerrit, logs, pipelines
from .store import LandingError, LandingStore

WORK_ITEMS, GERRIT, PIPELINES, LOGS = "work-items", "gerrit", "pipelines", "logs"
# Logs last: they walk the runs that pipelines landed.
SOURCES = (WORK_ITEMS, GERRIT, PIPELINES, LOGS)
GERRIT_AUTH = ("basic", "kerberos", "none")
INSTALL = "python -m pip install 'workflow-automations[cycle-time-ingest]'"
_DAYS = re.compile(r"(\d{1,4})d")
_SHOWN = 20
_ERROR_CHARS = 500
# This many runs without a single directory point at a wrong share or dir_template.
_SUSPICIOUS_RUNS = 5
_PROBE = pipelines.PipelineRun(
    id=1,
    definition_id=1,
    definition_name="probe",
    build_number="1",
    kind=None,
    status=None,
    result=None,
    queued_at=None,
    started_at=None,
    finished_at=None,
    topic=None,
    fetched_at="",
)


class SettingsError(ValueError):
    """An option that can't be used; nothing was fetched or landed."""


# ----------------------------------------------------------------------- settings


@dataclass(frozen=True)
class WorkItems:
    url: str
    project: str | None
    ids: list[int]
    queries: list[str]
    spec_items: dict[int, str] | None
    fields: ado.AdoFields


@dataclass(frozen=True)
class Gerrit:
    url: str
    query: str
    auth: str
    user: str | None
    password: str | None = field(repr=False)
    page_size: int


@dataclass(frozen=True)
class Pipelines:
    url: str
    project: str
    definitions: list[int] | None


@dataclass(frozen=True)
class Logs:
    root: Path
    rules: logs.LogRules
    definitions: pipelines.DefinitionMap


@dataclass(frozen=True)
class Settings:
    """Checked options. A source that is None doesn't run."""

    store: Path
    since: datetime | None
    until: datetime
    cert_dir: Path | None
    work_items: WorkItems | None
    gerrit: Gerrit | None
    pipelines: Pipelines | None
    logs: Logs | None


def add_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--store", type=Path, metavar="FILE", help="landing store; created when missing (required)"
    )
    parser.add_argument(
        "--only",
        action="append",
        choices=SOURCES,
        help="run only this source (repeatable; default: every source with settings)",
    )
    parser.add_argument(
        "--since",
        metavar="TIME",
        help="start of the Gerrit, pipeline and log window: ISO 8601 with a zone, or days back"
        " such as 14d",
    )
    parser.add_argument(
        "--until", metavar="TIME", help="end of the window, ISO 8601 with a zone (default: now)"
    )
    parser.add_argument(
        "--cert-dir",
        type=Path,
        metavar="DIR",
        help="extra CA certificates (*.pem, *.crt, in PEM form) for ADO and Gerrit",
    )
    parser.add_argument(
        "--ado-url", metavar="URL", help="ADO collection URL, for work items and pipelines"
    )
    parser.add_argument("--ado-project", metavar="NAME", help="project of the work items")
    parser.add_argument(
        "--ado-ids", type=Path, metavar="FILE", help="work item IDs to land, one per line"
    )
    parser.add_argument(
        "--ado-query",
        action="append",
        metavar="GUID",
        help="saved ADO query whose work items to land (repeatable)",
    )
    parser.add_argument(
        "--spec-items",
        type=Path,
        metavar="FILE",
        help="backlog-sync's spec_items.tsv: also land its ado_id work items",
    )
    parser.add_argument(
        "--team-field",
        default=ado.DEFAULT_TEAM_FIELD,
        metavar="FIELD",
        help="ADO field that names the team (default: %(default)s)",
    )
    parser.add_argument(
        "--rank-field",
        default=ado.DEFAULT_RANK_FIELD,
        metavar="FIELD",
        help="ADO field with the steering rank (default: %(default)s)",
    )
    parser.add_argument("--origin-date-field", metavar="FIELD", help="BRQ origin date field")
    parser.add_argument("--origin-kind-field", metavar="FIELD", help="BRQ origin kind field")
    parser.add_argument(
        "--extra-field",
        action="append",
        metavar="FIELD",
        help="another ADO field to land (repeatable)",
    )
    parser.add_argument("--gerrit-url", metavar="URL", help="Gerrit base URL")
    parser.add_argument(
        "--gerrit-query",
        default="",
        metavar="QUERY",
        help="Gerrit search that narrows the changes, without time or limit terms",
    )
    parser.add_argument(
        "--gerrit-auth",
        choices=GERRIT_AUTH,
        default="basic",
        help="basic is Gerrit's HTTP password; none is anonymous (default: %(default)s)",
    )
    parser.add_argument("--gerrit-user", metavar="NAME", help="user name for basic")
    parser.add_argument(
        "--gerrit-password-file",
        type=Path,
        metavar="FILE",
        help="file that holds only the HTTP password for basic",
    )
    parser.add_argument(
        "--gerrit-page-size",
        type=int,
        default=gerrit.DEFAULT_PAGE_SIZE,
        metavar="N",
        help="changes per request (default: %(default)s)",
    )
    parser.add_argument(
        "--pipelines-project", metavar="NAME", help="ADO project whose build runs to land"
    )
    parser.add_argument(
        "--definition",
        action="append",
        metavar="ID=KIND",
        help="pipeline definition, by ID or name, and its kind:"
        f" {', '.join(pipelines.KINDS)} (repeatable)",
    )
    parser.add_argument(
        "--mapped-runs-only",
        action="store_true",
        help="fetch only runs of the --definition pipelines, which must then be IDs",
    )
    parser.add_argument(
        "--share-root", type=Path, metavar="DIR", help="root of the build-log share"
    )
    parser.add_argument(
        "--log-rules", type=Path, metavar="FILE", help="JSON file with the log rules"
    )
    parser.add_argument(
        "--overwrite", action="store_true", help="let --write-options replace its file"
    )


def settings_from(args: argparse.Namespace, now: datetime) -> Settings:
    """Check every option of the sources that will run; read the local input files."""
    configured = {
        WORK_ITEMS: bool(args.ado_ids or args.ado_query or args.spec_items),
        GERRIT: bool(args.gerrit_url),
        PIPELINES: bool(args.pipelines_project),
        LOGS: bool(args.share_root or args.log_rules),
    }
    # Settings that belong to a source that would otherwise be skipped without a word.
    if args.ado_url and not (configured[WORK_ITEMS] or configured[PIPELINES]):
        raise SettingsError(
            "--ado-url needs --ado-ids, --ado-query or --spec-items for work items,"
            " or --pipelines-project for pipeline runs"
        )
    if not configured[GERRIT] and (
        args.gerrit_query or args.gerrit_user or args.gerrit_password_file
    ):
        raise SettingsError("the --gerrit options need --gerrit-url")
    if not configured[WORK_ITEMS] and (
        args.ado_project or args.origin_date_field or args.origin_kind_field or args.extra_field
    ):
        raise SettingsError(
            "--ado-project, --extra-field and the origin fields need --ado-ids, --ado-query"
            " or --spec-items"
        )
    if args.mapped_runs_only and not configured[PIPELINES]:
        raise SettingsError("--mapped-runs-only needs --pipelines-project")
    if args.definition and not (configured[PIPELINES] or configured[LOGS]):
        raise SettingsError("--definition needs --pipelines-project or --share-root")
    needs = {
        WORK_ITEMS: "--ado-ids, --ado-query or --spec-items",
        GERRIT: "--gerrit-url",
        PIPELINES: "--pipelines-project",
        LOGS: "--share-root and --log-rules",
    }
    for name in args.only or ():
        if not configured[name]:
            raise SettingsError(f"--only {name} needs {needs[name]}")
    chosen = {name for name in args.only or SOURCES if configured[name]}
    if not chosen:
        raise SettingsError("no source has settings; see cycle-time land --help")

    until = parse_time_option(args.until, "--until") if args.until else now
    since = None
    if args.since:
        days = _DAYS.fullmatch(args.since.strip())
        since = (
            until - timedelta(days=int(days[1]))
            if days
            else parse_time_option(args.since, "--since")
        )
        if since >= until:
            raise SettingsError("--since must be before --until")
    elif chosen - {WORK_ITEMS}:
        raise SettingsError("gerrit, pipelines and logs need --since")
    if args.cert_dir is not None and not args.cert_dir.is_dir():
        raise SettingsError(f"--cert-dir {args.cert_dir} is not a directory")
    if chosen & {WORK_ITEMS, PIPELINES}:
        _url(args.ado_url, "--ado-url")
    definitions = parse_definitions(args.definition or [])
    return Settings(
        store=args.store,
        since=since,
        until=until,
        cert_dir=args.cert_dir,
        work_items=_work_items(args) if WORK_ITEMS in chosen else None,
        gerrit=_gerrit(args, since, until) if GERRIT in chosen else None,
        pipelines=_pipelines(args, definitions) if PIPELINES in chosen else None,
        logs=_logs(args, definitions) if LOGS in chosen else None,
    )


def _work_items(args: argparse.Namespace) -> WorkItems:
    fields = ado.AdoFields(
        team=args.team_field,
        rank=args.rank_field,
        origin_date=args.origin_date_field,
        origin_kind=args.origin_kind_field,
        extra=tuple(args.extra_field or ()),
    )
    fields.requested()  # refuses identity fields
    return WorkItems(
        url=args.ado_url,
        project=args.ado_project,
        ids=ado.read_id_file(args.ado_ids) if args.ado_ids else [],
        queries=list(args.ado_query or []),
        spec_items=ado.read_spec_items(args.spec_items) if args.spec_items else None,
        fields=fields,
    )


def _gerrit(args: argparse.Namespace, since: datetime, until: datetime) -> Gerrit:
    _url(args.gerrit_url, "--gerrit-url")
    gerrit.build_query(args.gerrit_query, since, until)  # refuses time and limit terms
    if args.gerrit_page_size < 1:
        raise SettingsError("--gerrit-page-size must be at least 1")
    password = None
    if args.gerrit_auth == "basic":
        if not (args.gerrit_user and args.gerrit_password_file):
            raise SettingsError(
                "--gerrit-auth basic needs --gerrit-user and --gerrit-password-file"
                " (or use --gerrit-auth kerberos or none)"
            )
        try:
            password = args.gerrit_password_file.read_text(encoding="utf-8-sig").strip()
        except UnicodeDecodeError as exc:
            raise SettingsError(
                f"--gerrit-password-file {args.gerrit_password_file} is not UTF-8 text"
            ) from exc
        if not password or "\n" in password:
            raise SettingsError(
                f"--gerrit-password-file {args.gerrit_password_file} must hold one line"
            )
    if args.gerrit_auth != "kerberos":
        _ssl_context(args.cert_dir)  # refuses an unusable certificate
    if args.gerrit_auth != "basic" and (args.gerrit_user or args.gerrit_password_file):
        raise SettingsError(
            f"--gerrit-user and --gerrit-password-file don't go with {args.gerrit_auth}"
        )
    return Gerrit(
        url=args.gerrit_url,
        query=args.gerrit_query,
        auth=args.gerrit_auth,
        user=args.gerrit_user,
        password=password,
        page_size=args.gerrit_page_size,
    )


def _pipelines(args: argparse.Namespace, definitions: pipelines.DefinitionMap) -> Pipelines:
    ids = None
    if args.mapped_runs_only:
        if definitions.by_name or not definitions.by_id:
            raise SettingsError("--mapped-runs-only needs every --definition given by ID")
        ids = sorted(definitions.by_id)
    return Pipelines(args.ado_url, args.pipelines_project, ids)


def _logs(args: argparse.Namespace, definitions: pipelines.DefinitionMap) -> Logs:
    if not (args.share_root and args.log_rules):
        raise SettingsError("logs need both --share-root and --log-rules")
    if not (definitions.by_id or definitions.by_name):
        # Without kinds no run is a nightly, so no manifest would ever land.
        raise SettingsError("logs need --definition, to know which runs to walk")
    return Logs(args.share_root, read_log_rules(args.log_rules), definitions)


def read_json_object(path: Path, option: str) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SettingsError(f"{option} {path}: not JSON ({exc})") from exc
    if not isinstance(data, dict):
        raise SettingsError(f"{option} {path}: not a JSON object")
    return data


def read_log_rules(path: Path) -> logs.LogRules:
    """The ``--log-rules`` file, with every template and pattern tried once."""
    data = read_json_object(path, "--log-rules")
    try:
        rules = logs.LogRules.from_mapping(data)
        # A template is only read when a run is walked; try it now, on a made-up run.
        if logs.run_dir(Path(), rules, _PROBE) is None:
            raise SettingsError(f"dir_template {rules.dir_template!r} names no directory")
        globs = [rules.manifest_glob, *(tool.glob for tool in rules.tools)]
        if rules.bga_glob is not None:
            globs.append(rules.bga_glob)
        for pattern in globs:
            if not Path(pattern).parts:  # "" or "."
                raise SettingsError(f"glob {pattern!r} names no file")
            try:
                # pathlib checks a pattern on first use; 3.11 and 3.12 refuse "**.log".
                next(Path("/nonexistent").glob(pattern), None)
            except ValueError as exc:
                raise SettingsError(f"glob {pattern!r}: {exc}") from exc
    # Values of a wrong JSON type fail in whatever reads them first.
    except (ValueError, TypeError, AttributeError, LookupError) as exc:
        raise SettingsError(f"--log-rules {path}: {exc}") from exc
    return rules


def parse_definitions(pairs: Sequence[str]) -> pipelines.DefinitionMap:
    mapping: dict[str, str] = {}
    for pair in pairs:
        key, separator, kind = pair.rpartition("=")
        key = key.strip()
        if not separator or not key:
            raise SettingsError(f"--definition {pair!r} is not ID=KIND")
        if key in mapping:
            raise SettingsError(f"--definition {key} is given twice")
        mapping[key] = kind.strip()
    return pipelines.DefinitionMap.from_mapping(mapping)


def parse_time_option(text: str, option: str) -> datetime:
    try:
        value = datetime.fromisoformat(text.strip())
    except ValueError as exc:
        raise SettingsError(f"{option} {text!r} is not an ISO 8601 time") from exc
    if value.tzinfo is None:
        raise SettingsError(f"{option} {text!r} needs a zone, such as Z or +03:00")
    return value.astimezone(UTC)


def _url(value: str | None, option: str) -> None:
    if not value:
        raise SettingsError(f"{option} is required")
    # The URL is landed with the run and shown in errors. Don't quote it here either. An
    # "@" anywhere counts: a "/" or "#" in a password moves it out of the host part.
    if "@" in value:
        raise SettingsError(f"{option} must not hold a user name or password")
    try:
        parts = urllib.parse.urlsplit(value)
        valid = parts.scheme in ("http", "https") and parts.hostname and parts.port != 0
    except ValueError:  # a port that is no number, or a broken IPv6 host
        valid = False
    if not valid:
        raise SettingsError(f"{option} must be an http or https URL")


# -------------------------------------------------------------------- connections


@contextmanager
def ado_clients(url: str, cert_dir: Path | None) -> Iterator[Any]:
    """The SDK's client factory for a collection, with Kerberos."""
    bundle = session.ca_bundle(str(cert_dir)) if cert_dir else nullcontext(None)
    with bundle as path:
        yield session.connect(url.rstrip("/"), ca_bundle=path).clients


@contextmanager
def gerrit_transport(settings: Gerrit, cert_dir: Path | None) -> Iterator[gerrit.Transport]:
    if settings.auth == "kerberos":
        bundle = session.ca_bundle(str(cert_dir)) if cert_dir else nullcontext(None)
        with bundle as path:
            signed = session.kerberos_credentials(ca_bundle=path).signed_session()
            with signed:
                yield gerrit.session_transport(signed, settings.url)
        return
    yield gerrit.urllib_transport(
        settings.url, settings.user, settings.password, context=_ssl_context(cert_dir)
    )


def _ssl_context(cert_dir: Path | None) -> ssl.SSLContext | None:
    if cert_dir is None:
        return None
    context = ssl.create_default_context()
    for pattern in ("**/*.pem", "**/*.crt"):
        for path in sorted(cert_dir.glob(pattern)):
            data = path.read_bytes()
            if b"-----BEGIN" in data and b"CERTIFICATE-----" not in data:
                continue  # a key or a request
            try:
                if b"-----BEGIN" in data:
                    context.load_verify_locations(cafile=path)
                else:
                    context.load_verify_locations(cadata=data)  # DER
            except (ssl.SSLError, ValueError) as exc:
                raise SettingsError(f"--cert-dir: {path} is not a certificate ({exc})") from exc
    return context


# ------------------------------------------------------------------------ landing


@dataclass(frozen=True)
class Outcome:
    """What one source did: a summary line and anything the operator should look at."""

    source: str
    ok: bool
    text: str
    problems: tuple[str, ...] = ()


def run(settings: Settings, store: LandingStore, note: Callable[[str], None]) -> list[Outcome]:
    """Land each configured source; a failure is recorded and the next source still runs."""
    steps: list[tuple[str, Callable[[], tuple[str, list[str]]]]] = []
    if settings.work_items is not None:
        steps.append((WORK_ITEMS, lambda: _land_work_items(settings, store)))
    if settings.gerrit is not None:
        steps.append((GERRIT, lambda: _land_gerrit(settings, store)))
    if settings.pipelines is not None:
        steps.append((PIPELINES, lambda: _land_pipelines(settings, store)))
    if settings.logs is not None:
        steps.append((LOGS, lambda: _land_logs(settings, store)))
    return run_steps(steps, note)


def run_steps(
    steps: Sequence[tuple[str, Callable[[], tuple[str, list[str]]]]], note: Callable[[str], None]
) -> list[Outcome]:
    """Run each source's step, which returns a summary and its problems, whatever the
    other steps do."""
    outcomes: list[Outcome] = []
    for name, step in steps:
        note(f"{name}: fetching")
        try:
            text, problems = step()
        # Any error at all: SDK, HTTP, share and payload errors have no common base, and
        # none of them may cost the sources that come after. The run itself rolled back.
        except Exception as exc:
            outcomes.append(Outcome(name, False, reason(exc)))
        else:
            outcomes.append(Outcome(name, True, text, tuple(problems)))
    return outcomes


def reason(exc: Exception) -> str:
    if isinstance(exc, ImportError):
        return f"needs the 'cycle-time-ingest' extra: {INSTALL} ({exc})"
    text = " ".join(str(exc).split())
    if len(text) > _ERROR_CHARS:
        text = text[:_ERROR_CHARS] + "..."
    return f"{type(exc).__name__}: {text}" if text else type(exc).__name__


def _land_work_items(settings: Settings, store: LandingStore) -> tuple[str, list[str]]:
    source = settings.work_items
    with ado_clients(source.url, settings.cert_dir) as clients:
        result = ado.land(
            store,
            clients.get_work_item_tracking_client(),
            ids=source.ids,
            queries=source.queries,
            spec_items=source.spec_items,
            fields=source.fields,
            project=source.project,
        )
    problems = []
    if result.missing:
        problems.append(f"missing or unreadable work items: {listed(result.missing)}")
    return f"{len(result.landed)} work items, {result.new} new or changed", problems


def _land_gerrit(settings: Settings, store: LandingStore) -> tuple[str, list[str]]:
    source = settings.gerrit
    with gerrit_transport(source, settings.cert_dir) as transport:
        result = gerrit.ingest(
            store,
            transport,
            settings.since,
            settings.until,
            source.query,
            page_size=source.page_size,
            base_url=source.url,
        )
    return f"{result.changes} changes from Gerrit {result.gerrit_version}", []


def _land_pipelines(settings: Settings, store: LandingStore) -> tuple[str, list[str]]:
    source = settings.pipelines
    with ado_clients(source.url, settings.cert_dir) as clients:
        count = pipelines.land_runs(
            store,
            clients.get_build_client(),
            source.project,
            min_time=settings.since,
            max_time=settings.until,
            definitions=source.definitions,
        )
    return f"{count} runs", []


def _land_logs(settings: Settings, store: LandingStore) -> tuple[str, list[str]]:
    source = settings.logs
    check_share(source.root)
    with store.snapshot():
        landed, _ = pipelines.read_runs(store, source.definitions)
    window = [
        r
        for r in landed
        if r.queued_at is not None and settings.since <= r.queued_at <= settings.until
    ]
    runs = [r for r in window if r.kind is not None]
    problems = []
    if len(runs) < len(window):
        names = sorted({f"{r.definition_id} {r.definition_name}" for r in window if not r.kind})
        problems.append(
            f"{len(window) - len(runs)} runs not walked, their definitions have no"
            f" --definition: {listed(names)}"
        )
    if not runs:
        return "0 runs walked: the store has none to walk in the window", problems
    if len(runs) >= _SUSPICIOUS_RUNS and not any(
        (directory := logs.run_dir(source.root, source.rules, r)) and directory.is_dir()
        for r in runs
    ):
        raise OSError(
            f"none of {len(runs)} runs has a directory below {source.root}; check the share"
            f" and dir_template {source.rules.dir_template!r}"
        )
    walk = logs.land_logs(store, source.root, source.rules, runs)
    if walk.missing_dirs:
        problems.append(f"runs without a directory: {listed(walk.missing_dirs)}")
    if walk.missing_manifests:
        problems.append(f"nightlies without a manifest: {listed(walk.missing_manifests)}")
    problems += walk.problems
    return (
        f"{walk.runs} runs walked, {walk.excerpts} log excerpts, {walk.manifests} manifests"
        + (f", {walk.captures} bga captures" if source.rules.bga_glob is not None else ""),
        problems,
    )


def check_share(root: Path) -> None:
    """Refuse an unmounted share: a missing or an empty directory. Walking it would land
    "no logs" for every run, which later readers take as a fact."""
    if next(root.iterdir(), None) is None:
        raise OSError(f"{root} is empty; is the share mounted?")


def print_outcomes(outcomes: Sequence[Outcome]) -> bool:
    """Problems to stderr, one line per source to stdout; True when none failed."""
    for outcome in outcomes:
        for problem in outcome.problems:
            print(f"warning: {outcome.source}: {problem}", file=sys.stderr)
    ran = {outcome.source for outcome in outcomes}
    for outcome in outcomes:
        print(f"{outcome.source}: {'landed' if outcome.ok else 'FAILED,'} {outcome.text}")
    for name in SOURCES:
        if name not in ran:
            print(f"{name}: not run")
    return all(outcome.ok for outcome in outcomes)


def listed(values: Sequence[Any]) -> str:
    text = ", ".join(str(v) for v in values[:_SHOWN])
    return text if len(values) <= _SHOWN else f"{text} and {len(values) - _SHOWN} more"


# ------------------------------------------------------------------------ command


def _parser() -> tuple[argparse.ArgumentParser, argparse.ArgumentParser]:
    root = options.new_parser(prog="cycle-time")
    commands = root.add_subparsers(dest="command", required=True)
    parser = commands.add_parser(
        "land",
        help="load ADO, Gerrit, pipeline runs and build logs into the landing store",
        description="Load ADO work item histories, Gerrit changes, pipeline runs and build logs"
        " into the landing store. It only reads from those systems. A source runs when its"
        " settings are given; one that fails leaves the others landed (exit code 1).",
        # Else `--gerrit-password SECRET` would be read, and echoed, as the password file.
        allow_abbrev=False,
    )
    add_arguments(parser)
    options.add_options_file(parser)
    return root, parser


def _protect(args: argparse.Namespace) -> None:
    """--write-options may replace a file, but never one that this command reads or fills."""
    target = Path(args.write_options).resolve()
    for name in ("store", "ado_ids", "spec_items", "gerrit_password_file", "log_rules"):
        path = getattr(args, name)
        if path is not None and path.resolve() == target:
            raise SettingsError(f"--write-options would replace --{name.replace('_', '-')}")


def main(argv: Sequence[str], clock: Callable[[], datetime] = lambda: datetime.now(UTC)) -> int:
    root, _ = _parser()
    args, command = options.parse(root, argv)
    try:
        if args.write_options:
            _protect(args)
            print(f"Wrote {options.write_options(command, root, args, 'cycle-time land options')}")
            return 0
        options.require(root, args, ["--store"])
        settings = settings_from(args, clock())
        if settings.store.exists():
            store = LandingStore.open(settings.store, clock=clock)
        else:
            store = LandingStore.create(settings.store, clock=clock)
            print(f"created {settings.store}", file=sys.stderr)
    except (LandingError, ValueError, gerrit.GerritError, OSError) as exc:
        print(f"cycle-time: {exc}", file=sys.stderr)
        return 2
    with store:
        outcomes = run(settings, store, lambda text: print(text, file=sys.stderr, flush=True))
    return 0 if print_outcomes(outcomes) else 1
