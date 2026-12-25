"""Build-log share adapter for cycle time: land log excerpts and nightly manifests.

Every build run has one directory on the share. ``land_logs`` walks it and lands, under
source ``build-share``:

- ``log_dir`` (object ID: run ID): what the walk found, as JSON. ``found`` is false
  when the directory is missing, so a later reader can tell "no logs" from "never
  walked" and fall back to the pipeline's times.
- ``log_excerpt`` (object ID: ``<run>/<path>``): per tool log file, its first and last
  lines plus every line that matches the tool's start or finish pattern, each with its
  line number. The file's path, size, line count and SHA-256 go in the observation's
  meta. Only excerpts are kept because logs are large; time formats are parsed at read
  time, so a fix to the time parser needs no re-walk.
- ``manifest`` (object ID: ``<run>/<path>``): a nightly run's build manifest (repos,
  artifacts, hashes), byte for byte. Manifests are kept for two to three years while
  the share may expire logs and runs sooner; the landing store outlives the share.

``read_logs`` turns landed excerpts into per-tool start and finish times. A line whose
time carries a zone is ``explicit``; one without is read in the configured share zone
and flagged ``inferred``.
"""

from __future__ import annotations

import hashlib
import re
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..store import LandingStore

SOURCE = "build-share"
DIR_KIND = "log_dir"
EXCERPT_KIND = "log_excerpt"
MANIFEST_KIND = "manifest"
NIGHTLY = "nightly"
_CHUNK = 1 << 20
_FRACTION = re.compile(r"(\.\d{6})\d+")


class LogRulesError(ValueError):
    """A log rule that cannot be used."""


class RunLike(Protocol):
    """What the walker needs from a run (``pipelines.PipelineRun`` has it)."""

    id: int
    build_number: str | None
    definition_name: str | None
    kind: str | None


@dataclass(frozen=True)
class ToolRule:
    """How to find one tool's log in a run directory and read its start and finish.

    ``start`` and ``finish`` are regular expressions with a ``ts`` group. The first
    start line and the last finish line win. ``time_format`` is a ``strptime`` format;
    None reads ISO 8601 (``2026-12-01 09:00:00``, with or without a zone).
    """

    name: str
    glob: str
    start: re.Pattern[str]
    finish: re.Pattern[str]
    time_format: str | None = None

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> ToolRule:
        name = data.get("name")
        glob = data.get("glob")
        if not isinstance(name, str) or not name.strip():
            raise LogRulesError(f"tool rule {data!r} needs a name")
        if not isinstance(glob, str) or not glob.strip():
            raise LogRulesError(f"tool {name}: glob must be a non-empty pattern")
        _relative_pattern(glob, f"tool {name} glob")
        time_format = data.get("time_format")
        if time_format is not None and not isinstance(time_format, str):
            raise LogRulesError(f"tool {name}: time_format must be text")
        return cls(
            name=name,
            glob=glob,
            start=_pattern(data.get("start"), f"tool {name} start"),
            finish=_pattern(data.get("finish"), f"tool {name} finish"),
            time_format=time_format,
        )


@dataclass(frozen=True)
class LogRules:
    """The share layout and per-tool log rules.

    ``dir_template`` names a run's directory under the share root, with ``{id}``,
    ``{build_number}`` and ``{definition}`` fields. ``zone`` is the IANA zone of log
    times that carry none (the build machines' local time).
    """

    tools: tuple[ToolRule, ...]
    zone: str
    dir_template: str = "{build_number}"
    manifest_glob: str = "manifest*"
    head: int = 20
    tail: int = 20

    def __post_init__(self) -> None:
        try:
            ZoneInfo(self.zone)
        except (ZoneInfoNotFoundError, ValueError) as exc:
            raise LogRulesError(f"zone {self.zone!r} is not an IANA time zone") from exc
        names = [tool.name for tool in self.tools]
        if len(set(names)) != len(names):
            raise LogRulesError(f"tool names repeat: {names}")
        if self.head < 0 or self.tail < 0:
            raise LogRulesError("head and tail must not be negative")
        _relative_pattern(self.manifest_glob, "manifest_glob")

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> LogRules:
        tools = data.get("tools")
        if not isinstance(tools, list) or not tools:
            raise LogRulesError("log rules need a non-empty tools list")
        zone = data.get("zone")
        if not isinstance(zone, str):
            raise LogRulesError("log rules need a zone, such as Europe/Berlin")
        extra = {key: data[key] for key in ("dir_template", "manifest_glob") if key in data}
        for key in ("head", "tail"):
            if key in data:
                if type(data[key]) is not int:
                    raise LogRulesError(f"{key} must be an integer")
                extra[key] = data[key]
        return cls(tools=tuple(ToolRule.from_mapping(t) for t in tools), zone=zone, **extra)


@dataclass(frozen=True)
class ToolTimes:
    """One tool's log file with its start and finish, each with its zone source."""

    tool: str
    path: str
    started_at: datetime | None
    finished_at: datetime | None
    started_tz: str | None
    finished_tz: str | None
    sha256: str


@dataclass(frozen=True)
class RunLogs:
    found: bool
    path: str
    tools: tuple[ToolTimes, ...] = ()
    problems: tuple[str, ...] = ()


@dataclass
class WalkSummary:
    """What one ``land_logs`` call did, for the command's report."""

    runs: int = 0
    missing_dirs: list[int] = field(default_factory=list)
    excerpts: int = 0
    manifests: int = 0
    missing_manifests: list[int] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def run_dir(root: Path, rules: LogRules, run: RunLike) -> Path:
    """The run's directory under ``root``; a template that leaves ``root`` is refused."""
    try:
        name = rules.dir_template.format(
            id=run.id, build_number=run.build_number or "", definition=run.definition_name or ""
        )
    except (KeyError, IndexError, ValueError) as exc:
        raise LogRulesError(f"dir_template {rules.dir_template!r}: {exc}") from exc
    relative = Path(name)
    if not name.strip() or relative.is_absolute() or ".." in relative.parts:
        raise LogRulesError(f"build {run.id}: directory {name!r} is not below the share root")
    return Path(root) / relative


def land_logs(
    store: LandingStore,
    root: Path,
    rules: LogRules,
    runs: Iterable[RunLike],
) -> WalkSummary:
    """Walk each run's directory, then land everything in one landing run.

    The share is read before the run starts, so the store's write lock is held only
    while landing.
    """
    root = Path(root)
    summary = WalkSummary()
    walked = [_walk(root, rules, run, summary) for run in runs]
    params = {"root": str(root), "dir_template": rules.dir_template}
    with store.run(SOURCE, params=params) as landing:
        for run_id, listing, items in walked:
            landing.put_json(DIR_KIND, run_id, listing)
            for kind, object_id, body, content_type, meta, as_json in items:
                if as_json:
                    landing.put_json(kind, object_id, body, meta=meta)
                else:
                    landing.put(kind, object_id, body, content_type, meta=meta)
    return summary


def read_logs(
    store: LandingStore,
    rules: LogRules,
    run_ids: Iterable[int],
    *,
    as_of: datetime | str | None = None,
) -> dict[int, RunLogs]:
    """Per run, the tools' start and finish times from the latest walk of its directory.

    A run that was never walked is absent from the result.
    """
    wanted = {str(run_id): run_id for run_id in run_ids}
    by_tool = {tool.name: tool for tool in rules.tools}
    zone = ZoneInfo(rules.zone)
    excerpts: dict[str, Any] = {
        record.object_id: record for record in store.latest(SOURCE, EXCERPT_KIND, as_of=as_of)
    }
    result: dict[int, RunLogs] = {}
    for record in store.latest(SOURCE, DIR_KIND, as_of=as_of):
        if record.object_id not in wanted:
            continue
        run_id = wanted[record.object_id]
        listing = record.json()
        if not listing.get("found"):
            result[run_id] = RunLogs(found=False, path=listing.get("path", ""))
            continue
        tools: list[ToolTimes] = []
        problems: list[str] = []
        for item in listing.get("logs", []):
            excerpt = excerpts.get(f"{run_id}/{item['path']}")
            rule = by_tool.get(item["tool"])
            if rule is None:
                problems.append(f"{item['path']}: tool {item['tool']!r} has no rule now")
                continue
            if excerpt is None or excerpt.meta.get("sha256") != item["sha256"]:
                problems.append(f"{item['path']}: excerpt of this walk is not landed")
                continue
            times, issues = _tool_times(rule, item, excerpt.json(), zone)
            tools.append(times)
            problems += [f"{item['path']}: {issue}" for issue in issues]
        result[run_id] = RunLogs(True, listing["path"], tuple(tools), tuple(problems))
    return result


def parse_log_time(text: str, rule: ToolRule, zone: ZoneInfo) -> tuple[datetime, str]:
    """A log line's time as an aware datetime and its zone source."""
    if rule.time_format is not None:
        value = datetime.strptime(text, rule.time_format)
    else:
        cleaned = _FRACTION.sub(r"\1", text.strip())
        if cleaned.endswith(("Z", "z")):
            cleaned = cleaned[:-1] + "+00:00"
        value = datetime.fromisoformat(cleaned)
    if value.tzinfo is not None and value.utcoffset() is not None:
        return value, "explicit"
    return value.replace(tzinfo=zone), "inferred"


def _tool_times(
    rule: ToolRule, item: Mapping[str, str], excerpt: Mapping[str, Any], zone: ZoneInfo
) -> tuple[ToolTimes, list[str]]:
    started = finished = None
    issues: list[str] = []
    for number, line in excerpt.get("lines", []):
        if started is None:
            match = rule.start.search(line)
            if match:
                started = _parsed(match, rule, zone, number, issues)
        match = rule.finish.search(line)
        if match:
            finished = _parsed(match, rule, zone, number, issues) or finished
    if started is None:
        issues.append(f"no {rule.name} start line")
    if finished is None:
        issues.append(f"no {rule.name} finish line")
    times = ToolTimes(
        tool=rule.name,
        path=item["path"],
        started_at=started[0] if started else None,
        finished_at=finished[0] if finished else None,
        started_tz=started[1] if started else None,
        finished_tz=finished[1] if finished else None,
        sha256=item["sha256"],
    )
    return times, issues


def _parsed(
    match: re.Match[str], rule: ToolRule, zone: ZoneInfo, number: int, issues: list[str]
) -> tuple[datetime, str] | None:
    try:
        return parse_log_time(match.group("ts"), rule, zone)
    except ValueError as exc:
        issues.append(f"line {number}: unreadable time {match.group('ts')!r}: {exc}")
        return None


Item = tuple[str, str, Any, str, dict[str, Any], bool]


def _walk(
    root: Path, rules: LogRules, run: RunLike, summary: WalkSummary
) -> tuple[int, dict[str, Any], list[Item]]:
    summary.runs += 1
    directory = run_dir(root, rules, run)
    relative = directory.relative_to(root).as_posix()
    if not directory.is_dir():
        summary.missing_dirs.append(run.id)
        return run.id, {"found": False, "path": relative}, []
    base = directory.resolve()
    items: list[Item] = []
    listing: dict[str, Any] = {"found": True, "path": relative, "logs": [], "manifests": []}
    claimed: dict[str, str] = {}
    for rule in rules.tools:
        for file in _files(directory, base, rule.glob, summary, run.id):
            name = file.relative_to(directory).as_posix()
            if name in claimed:
                summary.problems.append(
                    f"build {run.id}: {name} matches tools {claimed[name]} and {rule.name};"
                    f" kept for {claimed[name]}"
                )
                continue
            claimed[name] = rule.name
            lines, meta = _excerpt(file, rule, rules.head, rules.tail)
            meta = {"path": name, "tool": rule.name, **meta}
            items.append((EXCERPT_KIND, f"{run.id}/{name}", {"lines": lines}, "", meta, True))
            listing["logs"].append({"path": name, "tool": rule.name, "sha256": meta["sha256"]})
            summary.excerpts += 1
    if run.kind == NIGHTLY:
        manifests = _files(directory, base, rules.manifest_glob, summary, run.id)
        if not manifests:
            summary.missing_manifests.append(run.id)
        for file in manifests:
            name = file.relative_to(directory).as_posix()
            body = file.read_bytes()
            meta = {"path": name, "sha256": hashlib.sha256(body).hexdigest(), "size": len(body)}
            json_file = file.suffix.lower() == ".json"
            content_type = "application/json" if json_file else "application/octet-stream"
            items.append((MANIFEST_KIND, f"{run.id}/{name}", body, content_type, meta, False))
            listing["manifests"].append({"path": name, "sha256": meta["sha256"]})
            summary.manifests += 1
    return run.id, listing, items


def _files(
    directory: Path, base: Path, pattern: str, summary: WalkSummary, run_id: int
) -> list[Path]:
    found = []
    for path in sorted(directory.glob(pattern)):
        if not path.is_file():
            continue
        if not path.resolve().is_relative_to(base):
            summary.problems.append(f"build {run_id}: {path.name} links outside its directory")
            continue
        found.append(path)
    return found


def _excerpt(
    path: Path, rule: ToolRule, head: int, tail: int
) -> tuple[list[list[Any]], dict[str, Any]]:
    """Head, tail and matching lines of a log, read once in a stream, with its hash."""
    digest = hashlib.sha256()
    size = 0
    kept: dict[int, str] = {}
    last: deque[tuple[int, str]] = deque(maxlen=tail) if tail else deque(maxlen=0)
    number = 0
    with path.open("rb") as handle:
        for raw in handle:
            digest.update(raw)
            size += len(raw)
            number += 1
            # Logs are not always UTF-8; a replaced byte keeps the line readable.
            line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
            if number <= head or rule.start.search(line) or rule.finish.search(line):
                kept[number] = line
            if tail:
                last.append((number, line))
    kept.update(dict(last))
    lines = [[n, kept[n]] for n in sorted(kept)]
    meta = {"sha256": digest.hexdigest(), "size": size, "line_count": number}
    return lines, meta


def _pattern(value: Any, where: str) -> re.Pattern[str]:
    if not isinstance(value, str) or not value:
        raise LogRulesError(f"{where} must be a regular expression")
    try:
        compiled = re.compile(value)
    except re.error as exc:
        raise LogRulesError(f"{where}: {exc}") from exc
    if "ts" not in compiled.groupindex:
        raise LogRulesError(f"{where} needs a (?P<ts>...) group for the time")
    return compiled


def _relative_pattern(pattern: str, where: str) -> None:
    parts = Path(pattern).parts
    if Path(pattern).is_absolute() or ".." in parts:
        raise LogRulesError(f"{where} {pattern!r} must stay inside the run directory")
