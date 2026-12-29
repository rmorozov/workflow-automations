"""Read backlog-sync's stage events file (value-stream.md "Stage events").

The file is JSON Lines: a header ``{"schema": "workflow-automations/value-stream-events",
"version": 1}``, then one event per line with ``uid``, ``kind``, ``at`` (UTC), ``at_source``
and ``evidence``. cycle-time only reads it; backlog-sync writes it (BS-023).

Another schema or version is refused. A kind this version does not know is skipped,
because adding a kind is a compatible change. Error messages name the line and the key,
never a value.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from workflow_automations.cycle_time.model import InputError, parse_time

SCHEMA = "workflow-automations/value-stream-events"
VERSION = 1
READINESS_KINDS = ("readiness_passed", "readiness_lost")
GATE_KINDS = ("gate_queued", "gate_decided", "gate_cleared")
KINDS = READINESS_KINDS + GATE_KINDS
AT_SOURCES = ("commit", "observed")


class EventsError(InputError):
    """The file is not a stage events file this version can read."""


@dataclass(frozen=True)
class Event:
    uid: str
    kind: str
    at: int  # UTC microseconds
    at_source: str
    evidence: dict[str, Any] = field(default_factory=dict, compare=False, repr=False)


@dataclass
class Events:
    events: list[Event]
    skipped: int = 0  # events of a kind this version does not know
    _by_uid: dict[str, list[Event]] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        for event in sorted(self.events, key=lambda e: e.at):  # stable: file order on ties
            self._by_uid.setdefault(event.uid, []).append(event)

    def of(self, uid: str, kinds: tuple[str, ...]) -> list[Event]:
        """The uid's events of those kinds, in time order (file order breaks ties)."""
        return [e for e in self._by_uid.get(uid, []) if e.kind in kinds]


def read(path: Path) -> Events:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except FileNotFoundError as exc:
        raise EventsError(f"{path}: no such events file") from exc
    except UnicodeDecodeError as exc:
        raise EventsError(f"{path}: not UTF-8") from exc
    if not lines:
        raise EventsError(f"{path}: empty; expected the {SCHEMA} header line")
    try:
        header = json.loads(lines[0])
    except json.JSONDecodeError as exc:
        raise EventsError(f"{path}:1: header is not JSON") from exc
    if not isinstance(header, dict) or header.get("schema") != SCHEMA:
        raise EventsError(f"{path}:1: not a {SCHEMA} file")
    version = header.get("version")
    if type(version) is not int or version != VERSION:
        raise EventsError(f"{path}:1: version must be {VERSION}; this cycle-time can't read it")
    events: list[Event] = []
    skipped = 0
    for n, line in enumerate(lines[1:], start=2):
        if not line.strip():
            continue
        where = f"{path}:{n}"
        try:
            raw = json.loads(line)
        except json.JSONDecodeError as exc:
            raise EventsError(f"{where}: not JSON") from exc
        if not isinstance(raw, dict):
            raise EventsError(f"{where}: not an event object")
        for key in ("uid", "kind"):
            if not isinstance(raw.get(key), str) or not raw[key]:
                raise EventsError(f"{where}: {key} must be a non-empty string")
        if raw["kind"] not in KINDS:
            skipped += 1
            continue
        if raw.get("at_source") not in AT_SOURCES:
            raise EventsError(f"{where}: at_source must be {' or '.join(AT_SOURCES)}")
        evidence = raw.get("evidence")
        if not isinstance(evidence, dict):
            raise EventsError(f"{where}: evidence must be an object")
        try:
            at = parse_time(raw.get("at"), "at")
        except InputError as exc:
            raise EventsError(f"{where}: at must be an ISO 8601 time with a zone") from exc
        events.append(Event(raw["uid"], raw["kind"], at, raw["at_source"], evidence))
    return Events(events, skipped)
