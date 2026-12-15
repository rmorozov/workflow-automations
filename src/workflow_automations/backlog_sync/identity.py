"""Durable identity registry ``identity.tsv`` (BS-009).

See docs/specs/backlog-sync.md "Identity registry". Each source identity
``(collection, ado_id)`` gets a UUIDv7 once, on first sight, and keeps it and its number
whatever the query order, area path, tier or held-back state. The registry has a
version; a run reads version N, stages its outputs, and commits N+1 with a
compare-and-swap, so of two concurrent runs only one wins and the other recomputes.

File format: a first line ``# backlog-sync identity registry version N``, then a
tab-separated header ``collection, ado_id, uid, number, first_seen, last_seen`` and one
row per source identity, sorted by collection and ADO ID.
"""

from __future__ import annotations

import os
import re
import secrets
import tempfile
import time
import uuid
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
from pathlib import Path

from workflow_automations.backlog_sync.model import NUMBER_RE, PROVISIONAL_PREFIX, valid_uid

COLUMNS = ("collection", "ado_id", "uid", "number", "first_seen", "last_seen")
VERSION_RE = re.compile(r"^# backlog-sync identity registry version (\d+)$")

Identity = tuple[str, int]  # (collection, ado_id)


class RegistryError(ValueError):
    """The registry or a proposed binding is inconsistent; nothing is written."""


class CommitConflict(RuntimeError):
    """The registry moved past the version this run read; reload and recompute."""


@dataclass(frozen=True)
class Binding:
    collection: str
    ado_id: int
    uid: str
    number: str  # empty when the item has no readable number (execution items)
    first_seen: str
    last_seen: str

    @property
    def identity(self) -> Identity:
        return (self.collection, self.ado_id)


@dataclass
class Registry:
    version: int
    bindings: dict[Identity, Binding]

    def by_uid(self) -> dict[str, Binding]:
        return {b.uid: b for b in self.bindings.values()}


def readable_number(value: str) -> bool:
    """A permanent readable number: the item grammar, never the reserved ``NEW-`` prefix.

    ``NEW-<full uid>`` is the provisional handle of an item born in the repository
    (docs/specs/backlog-sync.md, Item files); a registry binding is permanent, so it may
    never use that prefix.
    """
    return bool(NUMBER_RE.match(value)) and not value.startswith(PROVISIONAL_PREFIX)


def check_prefixes(prefixes: dict[str, str]) -> list[str]:
    """Prefixes whose allocated numbers would not be readable permanent numbers."""
    return [
        f"prefix {prefix!r} for {kind} cannot give readable numbers"
        for kind, prefix in sorted(prefixes.items())
        if not readable_number(f"{prefix}-0001")
    ]


def uuid7(now_ms: int | None = None, rand: bytes | None = None) -> str:
    """A UUIDv7 (RFC 9562): 48-bit Unix milliseconds, version, variant, random bits."""
    ms = int(time.time() * 1000) if now_ms is None else now_ms
    tail = secrets.token_bytes(10) if rand is None else rand
    value = (ms & ((1 << 48) - 1)) << 80 | int.from_bytes(tail, "big") & ((1 << 80) - 1)
    value = (value & ~(0xF << 76)) | (0x7 << 76)  # version 7
    value = (value & ~(0x3 << 62)) | (0x2 << 62)  # RFC variant
    return str(uuid.UUID(int=value))


def check_bindings(bindings: Iterable[Binding]) -> list[str]:
    """Conflicting bindings: one uid or one number with two source identities, bad values."""
    problems: list[str] = []
    uids: dict[str, Binding] = {}
    numbers: dict[str, Binding] = {}
    identities: dict[Identity, Binding] = {}
    for b in bindings:
        if b.identity in identities:
            problems.append(f"{b.collection} #{b.ado_id} is bound twice")
        identities[b.identity] = b
        if not valid_uid(b.uid):
            problems.append(f"{b.collection} #{b.ado_id}: uid {b.uid!r} is not a UUIDv7")
        if b.uid in uids:
            other = uids[b.uid]
            problems.append(f"uid {b.uid} is bound to #{other.ado_id} and #{b.ado_id}")
        uids[b.uid] = b
        if b.number:
            if not readable_number(b.number):
                problems.append(f"#{b.ado_id}: number {b.number!r} is not a readable number")
            if b.number in numbers:
                other = numbers[b.number]
                problems.append(f"number {b.number} is bound to #{other.ado_id} and #{b.ado_id}")
            numbers[b.number] = b
    return problems


def parse_registry(text: str, where: str = "identity.tsv") -> Registry:
    lines = text.splitlines()
    if not lines:
        raise RegistryError(f"{where}: empty; a new registry starts as version 0")
    match = VERSION_RE.match(lines[0])
    if not match:
        raise RegistryError(f"{where}: first line must be the registry version line")
    if len(lines) < 2 or tuple(lines[1].split("\t")) != COLUMNS:
        raise RegistryError(f"{where}: header must be {', '.join(COLUMNS)}")
    bindings: list[Binding] = []
    for number, line in enumerate(lines[2:], start=3):
        if not line.strip():
            continue
        cells = line.split("\t")
        if len(cells) != len(COLUMNS):
            raise RegistryError(f"{where}:{number}: expected {len(COLUMNS)} columns")
        collection, ado_id, uid, item_number, first, last = cells
        if not (ado_id.isascii() and ado_id.isdigit()) or ado_id != str(int(ado_id)):
            raise RegistryError(f"{where}:{number}: ado_id {ado_id!r} is not a work item ID")
        bindings.append(Binding(collection, int(ado_id), uid, item_number, first, last))
    problems = check_bindings(bindings)
    if problems:
        raise RegistryError(f"{where}: conflicting bindings: " + "; ".join(problems))
    return Registry(int(match.group(1)), {b.identity: b for b in bindings})


def format_registry(registry: Registry) -> str:
    lines = [f"# backlog-sync identity registry version {registry.version}", "\t".join(COLUMNS)]
    for b in sorted(registry.bindings.values(), key=lambda b: (b.collection, b.ado_id)):
        cells = (b.collection, str(b.ado_id), b.uid, b.number, b.first_seen, b.last_seen)
        lines.append("\t".join(cells))
    return "\n".join(lines) + "\n"


class RegistryStore:
    """``identity.tsv`` on disk, committed by compare-and-swap on its version.

    A missing file is version 0 with no bindings. ``commit`` takes an exclusive lock
    file beside the registry, re-reads the version on disk, and replaces the file only
    when it still equals the version the run started from.
    """

    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> Registry:
        if not self.path.exists():
            return Registry(0, {})
        try:
            text = self.path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise RegistryError(f"{self.path}: cannot read: {exc}") from exc
        return parse_registry(text, str(self.path))

    def commit(self, registry: Registry, expected_version: int) -> Registry:
        """Write ``registry`` as ``expected_version + 1``; ``CommitConflict`` if it moved."""
        problems = check_bindings(registry.bindings.values())
        if problems:
            raise RegistryError("conflicting bindings: " + "; ".join(problems))
        lock = self.path.with_name(self.path.name + ".lock")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError as exc:
            raise CommitConflict(f"{self.path} is being committed by another run") from exc
        try:
            os.close(fd)
            current = self.load().version
            if current != expected_version:
                raise CommitConflict(
                    f"{self.path} is at version {current}, this run read {expected_version}"
                )
            committed = Registry(expected_version + 1, dict(registry.bindings))
            fd2, tmp = tempfile.mkstemp(prefix=f".{self.path.name}.", dir=self.path.parent)
            try:
                with os.fdopen(fd2, "w", encoding="utf-8", newline="") as fh:
                    fh.write(format_registry(committed))
                os.replace(tmp, self.path)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
            return committed
        finally:
            os.unlink(lock)


@dataclass(frozen=True)
class Sighting:
    """One source identity seen by a run, with what the run knows about it."""

    collection: str
    ado_id: int
    item_type: str | None  # system-model type, None for execution/unknown items
    source_number: str | None
    first_seen: str
    last_seen: str

    @property
    def identity(self) -> Identity:
        return (self.collection, self.ado_id)


def bind(
    registry: Registry,
    sightings: Iterable[Sighting],
    prefixes: dict[str, str],
    mint: Callable[[], str] = uuid7,
) -> tuple[Registry, list[str]]:
    """Bindings for every sighting; returns the new registry (same version) and notes.

    Known identities keep their uid and number. New ones are minted in sorted identity
    order, so the result never depends on capture or query order. A missing number of a
    spec item is allocated from its type's prefix (next free value in the registry and in
    this run). Two source items claiming one number, or a number already bound to another
    identity, fail the run naming both, before anything is written.
    """
    sightings = sorted(sightings, key=lambda s: s.identity)
    bindings = dict(registry.bindings)
    notes: list[str] = []
    problems: list[str] = []

    def unnumbered(s: Sighting) -> bool:
        """New, or bound earlier without a number (e.g. unresolved, type then unknown)."""
        known = bindings.get(s.identity)
        return known is None or not known.number

    claims: dict[str, list[Sighting]] = {}
    for s in sightings:
        if s.source_number and unnumbered(s):
            claims.setdefault(s.source_number, []).append(s)
    taken = {b.number: b for b in bindings.values() if b.number}
    for number, claimants in sorted(claims.items()):
        if len(claimants) > 1:
            names = " and ".join(f"#{s.ado_id}" for s in claimants)
            problems.append(f"number {number} is claimed by {names}")
        elif number in taken:
            problems.append(
                f"number {number} of #{claimants[0].ado_id} is already bound to "
                f"#{taken[number].ado_id}"
            )
        elif not readable_number(number):
            reserved = number.startswith(PROVISIONAL_PREFIX)
            why = " (NEW- is reserved for provisional handles)" if reserved else ""
            problems.append(
                f"#{claimants[0].ado_id}: source number {number!r} is not a readable number{why}"
            )
    problems.extend(check_prefixes(prefixes))
    if problems:
        raise RegistryError("; ".join(problems))

    used = set(taken) | set(claims)
    for s in sightings:
        known = bindings.get(s.identity)
        if known is not None and known.number:
            if s.source_number and s.source_number != known.number:
                notes.append(
                    f"#{s.ado_id}: source number {s.source_number} differs from the registered "
                    f"{known.number}; the registered number is kept"
                )
            bindings[s.identity] = replace(
                known, first_seen=known.first_seen or s.first_seen, last_seen=s.last_seen
            )
            continue
        number = s.source_number or ""
        if not number and s.item_type and s.item_type in prefixes:
            number = _next_number(prefixes[s.item_type], used)
            notes.append(f"#{s.ado_id}: allocated number {number}")
        elif not number and s.item_type:
            raise RegistryError(f"#{s.ado_id} has no source number and no prefix for {s.item_type}")
        used.add(number)
        if known is not None:  # first number for an identity bound without one: keep its uid
            if number:
                notes.append(f"#{s.ado_id}: first number {number} for uid {known.uid}")
            bindings[s.identity] = replace(
                known,
                number=number,
                first_seen=known.first_seen or s.first_seen,
                last_seen=s.last_seen,
            )
            continue
        bindings[s.identity] = Binding(
            s.collection, s.ado_id, mint(), number, s.first_seen, s.last_seen
        )
    problems = check_bindings(bindings.values())
    if problems:
        raise RegistryError("conflicting bindings: " + "; ".join(problems))
    return Registry(registry.version, bindings), notes


def _next_number(prefix: str, used: set[str]) -> str:
    pattern = re.compile(rf"^{re.escape(prefix)}-(\d+)$")
    top = max((int(m.group(1)) for n in used if (m := pattern.match(n))), default=0)
    return f"{prefix}-{top + 1:04d}"
