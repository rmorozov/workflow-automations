"""ADO Pipelines adapter for cycle time: land validation build runs, read them as builds.

Three steps, each re-runnable on its own:

1. ``land_runs`` fetches build runs from ADO Pipelines through an azure-devops
   ``BuildClient`` and lands each run as the SDK serializes it (the REST shape) in the
   landing store, source ``ado-pipelines``, kind ``build``, object ID the run ID.
2. ``read_runs`` reads the latest landed payload of every run and classifies it by
   its pipeline definition through a configured ``DefinitionMap``, never by version
   digits: the patch field of ``a.b.c.d`` is overloaded (a review build has 999 there,
   and so can a review-devel build).
3. ``read_builds`` joins the runs with the build logs that ``logs.land_logs`` landed:
   log start and finish lines refine the pipeline's times, and a run without logs keeps
   the pipeline's times with ``ts_source = ado_pipeline``.

Only ``review`` runs are the CI gate. ``nightly``, ``review-devel`` and ``guard`` runs are
kept with their kind; a run whose definition is not in the map is kept with no kind and
reported in ``BuildReport.unmapped``. Call the readers inside ``store.snapshot()`` so
runs and logs come from the same committed state.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from ..store import LandingError, LandingStore, utc_stamp
from . import logs

SOURCE = "ado-pipelines"
KIND = "build"
KINDS = ("nightly", "review", "review-devel", "guard")
GATE_KIND = "review"
# ADO build results as the cycle-time input's build outcomes. A pipeline never says a
# failure was infrastructure; CT-010 infers that from what follows, so no "infra" here.
OUTCOMES = {
    "succeeded": "pass",
    "partiallySucceeded": "fail",
    "failed": "fail",
    "canceled": "canceled",
}


class IngestError(ValueError):
    """Adapter configuration or a landed payload that the adapter cannot use."""


@dataclass(frozen=True)
class DefinitionMap:
    """Pipeline definition, by ID or by name, to build kind."""

    by_id: Mapping[int, str]
    by_name: Mapping[str, str]

    @classmethod
    def from_mapping(cls, mapping: Mapping[str | int, str]) -> DefinitionMap:
        """Keys of digits (or ints) are definition IDs, other keys are names.

        An ID wins over a name, because a definition can be renamed but not renumbered.
        """
        by_id: dict[int, str] = {}
        by_name: dict[str, str] = {}
        for key, kind in mapping.items():
            if kind not in KINDS:
                raise IngestError(f"definition {key!r}: kind {kind!r} is not one of {KINDS}")
            if type(key) is int or (isinstance(key, str) and key.isdigit()):
                by_id[int(key)] = kind
            elif isinstance(key, str) and key.strip() and key == key.strip():
                by_name[key] = kind
            else:
                raise IngestError(f"definition {key!r} must be an ID or a name")
        return cls(by_id, by_name)

    def classify(self, definition_id: int | None, definition_name: str | None) -> str | None:
        if definition_id is not None and definition_id in self.by_id:
            return self.by_id[definition_id]
        if definition_name is not None:
            return self.by_name.get(definition_name)
        return None


@dataclass(frozen=True)
class PipelineRun:
    """One landed ADO build run, classified. Times are as ADO reported them (UTC)."""

    id: int
    definition_id: int | None
    definition_name: str | None
    build_number: str | None
    kind: str | None
    status: str | None
    result: str | None
    queued_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    topic: str | None
    fetched_at: str
    problems: tuple[str, ...] = ()

    @property
    def gate(self) -> bool:
        """True only for review runs, the ones that vote in Gerrit."""
        return self.kind == GATE_KIND

    @property
    def outcome(self) -> str | None:
        """``pass``, ``fail`` or ``canceled``; None while the run has no result."""
        return OUTCOMES.get(self.result or "")


@dataclass(frozen=True)
class Unmapped:
    definition_id: int | None
    definition_name: str | None
    runs: int


@dataclass(frozen=True)
class Build:
    """A run with its times refined by its logs.

    ``started_source``/``finished_source`` are ``log`` when a tool's log line gave the
    time, else ``ado_pipeline``. ``started_tz``/``finished_tz`` are the log line's zone
    source (``explicit`` or ``inferred``), or None for a pipeline time (ADO gives UTC).
    """

    run: PipelineRun
    queued_at: datetime | None
    started_at: datetime | None
    finished_at: datetime | None
    started_source: str
    finished_source: str
    started_tz: str | None
    finished_tz: str | None
    tools: tuple[logs.ToolTimes, ...]
    flags: tuple[str, ...]

    @property
    def ts_source(self) -> str:
        """``log`` when both ends come from logs, ``ado_pipeline`` when neither does,
        else ``mixed``."""
        sources = {self.started_source, self.finished_source}
        return sources.pop() if len(sources) == 1 else "mixed"


@dataclass(frozen=True)
class BuildReport:
    builds: list[Build]
    unmapped: list[Unmapped] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def fetch_runs(
    client: Any,
    project: str,
    *,
    min_time: datetime,
    max_time: datetime | None = None,
    definitions: Iterable[int] | None = None,
) -> list[dict[str, Any]]:
    """Every build run queued in ``[min_time, max_time]``, as REST JSON, following
    continuation tokens. Read-only.

    ``client`` is an azure-devops ``BuildClient`` (or a fake with the same
    ``get_builds``). Running and queued runs are included: a later fetch lands their
    finished payload as a new version.
    """
    utc_stamp(min_time)  # refuses a naive time before any request
    if max_time is not None:
        utc_stamp(max_time)
    ids = _definition_ids(definitions)
    runs: list[dict[str, Any]] = []
    seen_tokens: set[str] = set()
    token: str | None = None
    while True:
        response = client.get_builds(
            project,
            definitions=ids,
            min_time=min_time,
            max_time=max_time,
            query_order="queueTimeAscending",
            continuation_token=token,
        )
        page, token = _page(response)
        runs.extend(_as_json(build) for build in page)
        if not token:
            return runs
        if token in seen_tokens:
            raise IngestError(f"ADO returned continuation token {token!r} twice")
        seen_tokens.add(token)


def land_runs(
    store: LandingStore,
    client: Any,
    project: str,
    *,
    min_time: datetime,
    max_time: datetime | None = None,
    definitions: Iterable[int] | None = None,
) -> int:
    """Fetch runs, then land them in one landing run; returns how many were landed."""
    ids = _definition_ids(definitions)
    runs = fetch_runs(client, project, min_time=min_time, max_time=max_time, definitions=ids)
    params = {
        "project": project,
        "min_time": utc_stamp(min_time),
        "max_time": None if max_time is None else utc_stamp(max_time),
        "definitions": ids,
    }
    for build in runs:
        if type(build.get("id")) is not int:
            raise IngestError(f"build run without an integer id: {build.get('id')!r}")
    with store.run(SOURCE, params=params) as run:
        for build in runs:
            run.put_json(KIND, build["id"], build, fetched_at=run.started_at)
    return len(runs)


def read_runs(
    store: LandingStore,
    definitions: DefinitionMap,
    *,
    topic_keys: tuple[str, ...] = ("topic",),
    as_of: datetime | str | None = None,
) -> tuple[list[PipelineRun], list[Unmapped]]:
    """The latest payload of every landed run, classified, ordered by run ID.

    The topic is the first non-empty value of ``topic_keys`` in the run's
    ``templateParameters``, then its queue-time ``parameters``, then ``triggerInfo``.
    """
    runs = []
    for record in store.latest(SOURCE, KIND, as_of=as_of):
        data = record.json()
        if not isinstance(data, dict):
            raise IngestError(f"build {record.object_id} payload is not a JSON object")
        runs.append(_run(data, definitions, topic_keys, record.fetched_at))
    runs.sort(key=lambda run: run.id)
    counts = Counter((r.definition_id, r.definition_name) for r in runs if r.kind is None)
    unmapped = [
        Unmapped(definition_id, name, count)
        for (definition_id, name), count in sorted(counts.items(), key=_definition_order)
    ]
    return runs, unmapped


def read_builds(
    store: LandingStore,
    definitions: DefinitionMap,
    rules: logs.LogRules | None = None,
    *,
    topic_keys: tuple[str, ...] = ("topic",),
    as_of: datetime | str | None = None,
) -> BuildReport:
    """Runs joined with their landed logs; without ``rules``, pipeline times only."""
    runs, unmapped = read_runs(store, definitions, topic_keys=topic_keys, as_of=as_of)
    found = logs.read_logs(store, rules, [r.id for r in runs], as_of=as_of) if rules else {}
    builds = []
    problems = [
        f"definition {u.definition_id} {u.definition_name!r} is not in the definition map"
        f" ({u.runs} runs)"
        for u in unmapped
    ]
    for run in runs:
        run_logs = found.get(run.id)
        build = _build(run, run_logs, rules is not None)
        builds.append(build)
        problems += [f"build {run.id}: {problem}" for problem in run.problems]
        if run_logs is not None:
            problems += [f"build {run.id}: {problem}" for problem in run_logs.problems]
    return BuildReport(builds, unmapped, problems)


def _build(run: PipelineRun, run_logs: logs.RunLogs | None, walked: bool) -> Build:
    flags: list[str] = []
    if run.kind is None:
        flags.append("unmapped_definition")
    if run.topic is None:
        flags.append("no_topic")
    if run.problems:
        flags.append("bad_payload")
    if walked:
        if run_logs is None:
            flags.append("logs_not_walked")
        elif not run_logs.found:
            flags.append("log_dir_missing")
        elif run_logs.expired:
            flags.append("logs_expired")
    tools = run_logs.tools if run_logs is not None else ()
    starts = [(t.started_at, t.started_tz) for t in tools if t.started_at is not None]
    ends = [(t.finished_at, t.finished_tz) for t in tools if t.finished_at is not None]
    if walked and run_logs is not None and run_logs.found and not (starts or ends):
        flags.append("no_log_times")
    started_at, started_source, started_tz = run.started_at, "ado_pipeline", None
    if starts:
        started_at, started_tz = min(starts, key=lambda pair: pair[0])
        started_source = "log"
    finished_at, finished_source, finished_tz = run.finished_at, "ado_pipeline", None
    if ends:
        finished_at, finished_tz = max(ends, key=lambda pair: pair[0])
        finished_source = "log"
    if any(tz == "inferred" for tz in (started_tz, finished_tz)):
        flags.append("tz_inferred")
    if started_at is not None and finished_at is not None and finished_at < started_at:
        flags.append("finish_before_start")
    if _outside_window(
        run, started_source == "log" and started_at, finished_source == "log" and finished_at
    ):
        flags.append("log_outside_pipeline_window")
    return Build(
        run=run,
        queued_at=run.queued_at,
        started_at=started_at,
        finished_at=finished_at,
        started_source=started_source,
        finished_source=finished_source,
        started_tz=started_tz,
        finished_tz=finished_tz,
        tools=tuple(tools),
        flags=tuple(flags),
    )


# Log clocks and the ADO server's clock differ a little; beyond this a log time outside
# the run's queue-to-finish window points at a wrong zone or a wrong directory.
WINDOW_SLACK = timedelta(minutes=5)


def _outside_window(run: PipelineRun, log_start: Any, log_finish: Any) -> bool:
    if log_start and run.queued_at is not None and log_start < run.queued_at - WINDOW_SLACK:
        return True
    return bool(
        log_finish and run.finished_at is not None and log_finish > run.finished_at + WINDOW_SLACK
    )


def _run(
    data: dict[str, Any],
    definitions: DefinitionMap,
    topic_keys: tuple[str, ...],
    fetched_at: str,
) -> PipelineRun:
    build_id = data.get("id")
    if type(build_id) is not int:
        raise IngestError(f"build payload without an integer id: {build_id!r}")
    where = f"build {build_id}"
    definition = data.get("definition") or {}
    if not isinstance(definition, dict):
        raise IngestError(f"{where}: definition is not an object")
    definition_id = definition.get("id")
    if definition_id is not None and type(definition_id) is not int:
        raise IngestError(f"{where}: definition id {definition_id!r} is not an integer")
    definition_name = _text(definition.get("name"), f"{where} definition name")
    problems: list[str] = []
    return PipelineRun(
        id=build_id,
        definition_id=definition_id,
        definition_name=definition_name,
        build_number=_text(data.get("buildNumber"), f"{where} buildNumber"),
        kind=definitions.classify(definition_id, definition_name),
        status=_text(data.get("status"), f"{where} status"),
        result=_text(data.get("result"), f"{where} result"),
        queued_at=_time(data.get("queueTime"), f"{where} queueTime"),
        started_at=_time(data.get("startTime"), f"{where} startTime"),
        finished_at=_time(data.get("finishTime"), f"{where} finishTime"),
        topic=_topic(data, topic_keys, problems),
        fetched_at=fetched_at,
        problems=tuple(problems),
    )


def _topic(data: dict[str, Any], keys: tuple[str, ...], problems: list[str]) -> str | None:
    sources: list[Any] = [data.get("templateParameters")]
    parameters = data.get("parameters")
    if isinstance(parameters, str) and parameters.strip():
        # Queue-time variables arrive as a JSON string inside the JSON payload.
        try:
            sources.append(json.loads(parameters))
        except json.JSONDecodeError as exc:
            problems.append(f"parameters is not JSON: {exc}")
    sources.append(data.get("triggerInfo"))
    for source in sources:
        if not isinstance(source, dict):
            continue
        for key in keys:
            value = source.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


# ADO writes up to seven fractional digits; datetime takes six.
_FRACTION = re.compile(r"(\.\d{6})\d+")


def parse_time(value: str, where: str) -> datetime:
    """An ISO 8601 time with a zone, as ADO and msrest write it."""
    text = _FRACTION.sub(r"\1", value)
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError as exc:
        raise IngestError(f"{where}: {value!r} is not an ISO 8601 time") from exc
    if parsed.tzinfo is None:
        raise IngestError(f"{where}: {value!r} has no time zone")
    return parsed


def _time(value: Any, where: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise IngestError(f"{where}: {value!r} is not a time")
    return parse_time(value, where)


def _text(value: Any, where: str) -> str | None:
    if value is None or isinstance(value, str):
        return value
    raise IngestError(f"{where}: {value!r} is not text")


def _definition_order(item: tuple[tuple[int | None, str | None], int]) -> tuple[Any, ...]:
    (definition_id, name), _ = item
    return (definition_id is None, definition_id or 0, name or "")


def _page(response: Any) -> tuple[list[Any], str | None]:
    # azure-devops 7.x returns GetBuildsResponseValue (value + continuation_token).
    # Older clients return a plain list and drop the token, which would silently cut
    # the result at the server's page size.
    if isinstance(response, list):
        raise IngestError(
            "get_builds returned a list without a continuation token; use azure-devops 7.1 or later"
        )
    value = getattr(response, "value", None)
    if not isinstance(value, list):
        raise IngestError(f"get_builds returned {type(response).__name__}, not a page of runs")
    return value, getattr(response, "continuation_token", None) or None


def _definition_ids(definitions: Iterable[int] | None) -> list[int] | None:
    if definitions is None:
        return None
    ids = list(definitions)
    if not ids or any(type(i) is not int for i in ids):
        # ADO reads an empty definitions filter as "all definitions".
        raise IngestError(f"definitions must be a non-empty list of IDs, or None: {ids!r}")
    return sorted(set(ids))


def _as_json(build: Any) -> dict[str, Any]:
    """A run as REST JSON: SDK models serialize to the REST shape (camelCase, ISO times)."""
    if isinstance(build, dict):
        return build
    serialize = getattr(build, "serialize", None)
    if serialize is None:
        raise LandingError(f"build run {build!r} is neither a dict nor an SDK model")
    data = serialize(keep_readonly=True)
    if not isinstance(data, dict):
        raise IngestError(f"build run serialized to {type(data).__name__}, not an object")
    return data
