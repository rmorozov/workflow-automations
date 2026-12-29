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
- ``bga_capture`` (object ID: ``<run>/<path>``), only with a ``bga_glob`` rule: when
  BuildStream ran and what each of its tasks did, from bga's capture (see ``bga.py``).

``read_logs`` turns landed excerpts into per-tool start and finish times. A line whose
time carries a zone is ``explicit``; one without is read in the configured share zone
and flagged ``inferred``.
"""

from __future__ import annotations

import errno
import fnmatch
import hashlib
import os
import re
import string
from collections import deque
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from ..store import LandingStore, utc_stamp
from . import bga

SOURCE = "build-share"
DIR_KIND = "log_dir"
EXCERPT_KIND = "log_excerpt"
MANIFEST_KIND = "manifest"
CAPTURE_KIND = "bga_capture"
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
    # bga captures in a run directory: run-context.json files or bundles; None: not looked for.
    bga_glob: str | None = None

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
        if self.bga_glob is not None:
            if not isinstance(self.bga_glob, str) or not self.bga_glob.strip():
                raise LogRulesError("bga_glob must be a non-empty pattern")
            _relative_pattern(self.bga_glob, "bga_glob")

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> LogRules:
        tools = data.get("tools")
        if not isinstance(tools, list) or not tools:
            raise LogRulesError("log rules need a non-empty tools list")
        zone = data.get("zone")
        if not isinstance(zone, str):
            raise LogRulesError("log rules need a zone, such as Europe/Berlin")
        texts = ("dir_template", "manifest_glob", "bga_glob")
        extra = {key: data[key] for key in texts if key in data}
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
    """What the walks of one run's directory left in the store.

    ``found`` is true when any walk found the directory. ``expired`` is true when a log
    used here is gone from the latest walk (share retention): its landed excerpt still
    gives the times.
    """

    found: bool
    path: str
    tools: tuple[ToolTimes, ...] = ()
    problems: tuple[str, ...] = ()
    expired: bool = False
    captures: tuple[bga.Capture, ...] = ()


@dataclass
class WalkSummary:
    """What one ``land_logs`` call did, for the command's report."""

    runs: int = 0
    missing_dirs: list[int] = field(default_factory=list)
    excerpts: int = 0
    manifests: int = 0
    captures: int = 0
    missing_manifests: list[int] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)


def run_dir(root: Path, rules: LogRules, run: RunLike) -> Path | None:
    """The run's directory under ``root``, or None when a field the template uses is
    empty, ``.`` or ``..`` (the run can't be located). A name that leaves ``root`` is refused."""
    fields = {
        "id": str(run.id),
        "build_number": run.build_number or "",
        "definition": run.definition_name or "",
    }
    try:
        used = {f for _, f, _, _ in string.Formatter().parse(rules.dir_template) if f}
        name = rules.dir_template.format(**fields)
    except (KeyError, IndexError, ValueError) as exc:
        raise LogRulesError(f"dir_template {rules.dir_template!r}: {exc}") from exc
    if any(fields[f].strip() in ("", ".", "..") for f in used):
        return None
    relative = Path(name)
    if not relative.parts:
        return None  # "." or similar names the share root itself
    if relative.is_absolute() or relative.drive or ".." in relative.parts:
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
    walked = []
    for run in runs:
        # Taken before the directory is read, unlike `fetched_at`: a file written since
        # may be missing from the listing.
        began = store.now()
        walk = _walk(root, rules, run, summary)
        if walk is not None:
            run_id, listing, items, skipped = walk
            meta = {"walk_started": began, "manifests_skipped": skipped}
            walked.append((run_id, listing, items, meta))
    params = {"root": str(root), "dir_template": rules.dir_template}
    with store.run(SOURCE, params=params) as landing:
        # One time for the whole walk, so an as_of never splits a listing from its files.
        when = landing.started_at
        for run_id, listing, items, seen in walked:
            landing.put_json(DIR_KIND, run_id, listing, meta=seen, fetched_at=when)
            for kind, object_id, body, content_type, meta, as_json in items:
                if as_json:
                    landing.put_json(kind, object_id, body, meta=meta, fetched_at=when)
                else:
                    landing.put(kind, object_id, body, content_type, meta=meta, fetched_at=when)
    return summary


def read_logs(
    store: LandingStore,
    rules: LogRules,
    run_ids: Iterable[int],
    *,
    as_of: datetime | str | None = None,
) -> dict[int, RunLogs]:
    """Per run, the tools' start and finish times from every walk of its directory.

    Walks are read oldest first and a newer walk's file replaces an older one's, so a
    changed log counts in its latest form. A log that a later walk no longer sees (the
    share expired it, or the whole directory) is still read from its landed excerpt,
    and the run is marked ``expired``. A run that was never walked is absent.
    """
    cutoff = None if as_of is None else utc_stamp(as_of)
    by_tool = {tool.name: tool for tool in rules.tools}
    zone = ZoneInfo(rules.zone)
    result: dict[int, RunLogs] = {}
    for run_id in run_ids:
        walks = [
            (record, record.json())
            for record in store.history(SOURCE, DIR_KIND, run_id)
            if cutoff is None or record.fetched_at <= cutoff
        ]
        if not walks:
            continue
        latest = walks[-1][1]
        path = latest.get("path", "")
        globs = latest.get("globs", {})
        files: dict[str, dict[str, str]] = {}
        for _, listing in walks:
            if not listing.get("found") or listing.get("path") != path:
                continue  # another directory: the template has changed since
            for item in listing.get("logs", []):
                # A changed glob makes the latest walk authoritative for that tool, so a
                # narrowed rule drops files instead of keeping them as "expired".
                if listing.get("globs", {}).get(item["tool"]) == globs.get(item["tool"]):
                    files[item["path"]] = item
        current = {item["path"] for item in latest.get("logs", [])} if latest["found"] else set()
        found = any(listing.get("found") and listing.get("path") == path for _, listing in walks)
        tools: list[ToolTimes] = []
        problems: list[str] = []
        expired = False
        for name in sorted(files):
            item = files[name]
            rule = by_tool.get(item["tool"])
            if rule is None:
                problems.append(f"{name}: tool {item['tool']!r} has no rule now")
                continue
            excerpt = _landed_version(store, EXCERPT_KIND, run_id, item, cutoff)
            if excerpt is None:
                problems.append(f"{name}: excerpt of this walk is not landed")
                continue
            if name not in current:
                expired = True
                problems.append(f"{name}: gone from the latest walk; landed excerpt used")
            times, issues = _tool_times(rule, item, excerpt.json(), zone)
            tools.append(times)
            problems += [f"{name}: {issue}" for issue in issues]
        captures: list[bga.Capture] = []
        if rules.bga_glob is not None:
            listings = [w for _, w in walks if w.get("found") and w.get("path") == path]
            captures = _captures(store, run_id, listings, latest, cutoff, problems)
        result[run_id] = RunLogs(
            found, path, tuple(tools), tuple(problems), expired, tuple(captures)
        )
    return result


def _captures(
    store: LandingStore,
    run_id: int,
    listings: list[dict[str, Any]],
    latest: Mapping[str, Any],
    cutoff: str | None,
    problems: list[str],
) -> list[bga.Capture]:
    """The run's bga captures from walks with the latest walk's glob, newest version of each.
    One that a later walk no longer sees is still used: the store outlives the share."""
    files: dict[str, dict[str, str]] = {}
    for listing in listings:
        if listing.get("bga_glob") == latest.get("bga_glob"):
            files.update({item["path"]: item for item in listing.get("captures", [])})
    captures = []
    seen: set[str] = set()
    for name, item in sorted(files.items()):
        if item["sha256"] in seen:
            continue  # the same capture as a directory and as its bundle
        seen.add(item["sha256"])
        landed = _landed_version(store, CAPTURE_KIND, run_id, item, cutoff)
        if landed is None:
            problems.append(f"{name}: capture of this walk is not landed")
            continue
        try:
            captures.append(bga.parse(name, landed.json()))
        except (bga.CaptureError, RecursionError) as exc:
            problems.append(f"bga capture {name} left out: {exc}")
    return captures


def _landed_version(
    store: LandingStore, kind: str, run_id: int, item: Mapping[str, str], cutoff: str | None
) -> Any:
    """The landed form of the file version a walk listed, matched by its hash."""
    matches = [
        record
        for record in store.history(SOURCE, kind, f"{run_id}/{item['path']}")
        if record.meta.get("sha256") == item["sha256"]
        and (cutoff is None or record.fetched_at <= cutoff)
    ]
    return matches[-1] if matches else None


def parse_log_time(text: str, rule: ToolRule, zone: ZoneInfo) -> tuple[datetime, str, str | None]:
    """A log line's time in UTC, its zone source, and a DST note.

    The time is returned in UTC: a time that kept the ``ZoneInfo`` would subtract by
    wall clock across a DST change. The note is ``ambiguous`` for a local time that
    happens twice (the earlier one is used) and ``nonexistent`` for one in the gap.
    """
    if rule.time_format is not None:
        value = datetime.strptime(text, rule.time_format)
    else:
        cleaned = _FRACTION.sub(r"\1", text.strip())
        if cleaned.endswith(("Z", "z")):
            cleaned = cleaned[:-1] + "+00:00"
        value = datetime.fromisoformat(cleaned)
    if value.tzinfo is not None and value.utcoffset() is not None:
        return value.astimezone(UTC), "explicit", None
    value = value.replace(tzinfo=None)
    first = value.replace(tzinfo=zone, fold=0)
    note = None
    if first.utcoffset() != value.replace(tzinfo=zone, fold=1).utcoffset():
        back = first.astimezone(UTC).astimezone(zone).replace(tzinfo=None)
        note = "ambiguous" if back == value else "nonexistent"
    return first.astimezone(UTC), "inferred", note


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
        value, source, note = parse_log_time(match.group("ts"), rule, zone)
    except ValueError as exc:
        issues.append(f"line {number}: unreadable time {match.group('ts')!r}: {exc}")
        return None
    if note is not None:
        issues.append(f"line {number}: local time {match.group('ts')!r} is {note} in {zone.key}")
    return value, source


Item = tuple[str, str, Any, str, dict[str, Any], bool]


def _walk(
    root: Path, rules: LogRules, run: RunLike, summary: WalkSummary
) -> tuple[int, dict[str, Any], list[Item], int | None] | None:
    """The run's ID, its listing, what to land, and how many manifests were seen but not
    landed, or places that could not be searched for one (None: none were looked for)."""
    summary.runs += 1
    directory = run_dir(root, rules, run)
    if directory is None:
        summary.problems.append(
            f"build {run.id}: a field of {rules.dir_template!r} is empty or a dot; not walked"
        )
        return None
    relative = directory.relative_to(root).as_posix()
    globs = {rule.name: rule.glob for rule in rules.tools}
    if not directory.is_dir():
        summary.missing_dirs.append(run.id)
        missing = {"found": False, "path": relative, "globs": globs}
        if rules.bga_glob is not None:
            missing["bga_glob"] = rules.bga_glob
        return run.id, missing, [], None
    base = directory.resolve()
    if not base.is_relative_to(root.resolve()):
        summary.problems.append(f"build {run.id}: {relative} links outside the share; not walked")
        return None
    items: list[Item] = []
    listing: dict[str, Any] = {
        "found": True,
        "path": relative,
        "globs": globs,
        "logs": [],
        "manifests": [],
    }
    skipped: int | None = None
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
        skipped = 0
        if not manifests:
            summary.missing_manifests.append(run.id)
            skipped = _hidden_manifests(directory, rules.manifest_glob, summary, run.id)
        for file in manifests:
            name = file.relative_to(directory).as_posix()
            body = file.read_bytes()
            meta = {"path": name, "sha256": hashlib.sha256(body).hexdigest(), "size": len(body)}
            json_file = file.suffix.lower() == ".json"
            content_type = "application/json" if json_file else "application/octet-stream"
            items.append((MANIFEST_KIND, f"{run.id}/{name}", body, content_type, meta, False))
            listing["manifests"].append({"path": name, "sha256": meta["sha256"]})
            summary.manifests += 1
    if rules.bga_glob is not None:
        listing["bga_glob"] = rules.bga_glob
        listing["captures"] = []
        for file in _files(directory, base, rules.bga_glob, summary, run.id):
            name = file.relative_to(directory).as_posix()
            try:
                body, sha256 = bga.excerpt(file, base)
            except (bga.CaptureError, OSError) as exc:
                summary.problems.append(f"build {run.id}: bga capture {name}: {exc}")
                continue
            meta = {"path": name, "sha256": sha256}
            items.append((CAPTURE_KIND, f"{run.id}/{name}", body, "", meta, True))
            listing["captures"].append(meta)
            summary.captures += 1
    return run.id, listing, items, skipped


def _hidden_manifests(directory: Path, pattern: str, summary: WalkSummary, run_id: int) -> int:
    """Signs that a directory without a landed manifest may have one after all.

    `glob` passes over a directory or link it can't follow without an error, so the tree is
    listed again. Below a glob with a directory part, any link that is not a file may hide one."""
    last, nested = Path(pattern).parts[-1], len(Path(pattern).parts) > 1
    hidden = {path.relative_to(directory).as_posix() for path in directory.glob(pattern)}
    errors: list[OSError] = []
    for here, dirs, files in os.walk(directory, onerror=errors.append):
        if not os.access(here, os.X_OK):
            errors.append(PermissionError(errno.EACCES, os.strerror(errno.EACCES), here))
        for name in dirs + files:
            path = Path(here, name)
            if os.path.isfile(path):
                continue  # a match that `_files` skipped and reported, or not a manifest
            if fnmatch.fnmatchcase(name, last) or (nested and path.is_symlink()):
                relative = path.relative_to(directory).as_posix()
                hidden.add(relative)
                summary.problems.append(
                    f"build {run_id}: {relative!r} is not a readable file; it may hide a manifest"
                )
        if not nested:
            break
    for error in errors:
        summary.problems.append(f"build {run_id}: can't look for a manifest: {error}")
    return len(errors) + len(hidden)


def _files(
    directory: Path, base: Path, pattern: str, summary: WalkSummary, run_id: int
) -> list[Path]:
    found = []
    for path in sorted(directory.glob(pattern)):
        if not path.is_file():
            continue
        name = path.relative_to(directory).as_posix()
        if not path.resolve().is_relative_to(base):
            summary.problems.append(f"build {run_id}: {name} links outside its directory")
            continue
        try:
            name.encode("utf-8")
        except UnicodeEncodeError:
            summary.problems.append(f"build {run_id}: {name!r} is not a UTF-8 name; skipped")
            continue
        if any(part != part.strip() for part in Path(name).parts):
            summary.problems.append(f"build {run_id}: {name!r} has outer spaces; skipped")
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
