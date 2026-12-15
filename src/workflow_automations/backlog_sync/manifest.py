"""The private active manifest and coverage generations (BS-013).

docs/specs/backlog-sync.md, "Item files", paired transitions: consumers never read a
branch tip. They read the **active manifest**, which names the open revision, the
restricted revision and the coverage generation as one pair. The state directory is
private (restricted tier) and holds::

    STATE/
      manifests/00000001.json    one file per manifest serial; the highest is active
      generations/1/coverage.tsv one directory per coverage (and later registry) generation

Both kinds of entry are immutable once written. A new entry is first written in full
to a temporary file and synced, then published with ``os.link``, which fails when the
target name exists. That makes the publish a compare-and-swap: of two writers that both
read serial N, exactly one creates serial N + 1, and a crash leaves either no entry or a
complete one, never a partial file.
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass
from pathlib import Path

MANIFEST_DIR = "manifests"
GENERATION_DIR = "generations"
COVERAGE_NAME = "coverage.tsv"
BINDINGS_NAME = "bindings.tsv"
MANIFEST_RE = re.compile(r"^(\d{8})\.json$")
GENERATION_RE = re.compile(r"^[1-9]\d*$")
SHA_RE = re.compile(r"^[0-9a-f]{40}(?:[0-9a-f]{24})?$")


class ManifestError(Exception):
    """The state directory is missing, malformed or inconsistent."""


class CasConflict(ManifestError):
    """Another writer advanced the manifest first; the caller's view is stale."""


@dataclass(frozen=True)
class Manifest:
    """One active-manifest entry: the pair of revisions and the coverage generation."""

    serial: int
    open: str
    restricted: str
    generation: int

    def to_json(self) -> str:
        return json.dumps(asdict(self), indent=2, sort_keys=True) + "\n"

    def base(self) -> tuple[str, str, int]:
        return (self.open, self.restricted, self.generation)


def _fsync_dir(path: Path) -> None:
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _publish(target: Path, data: bytes) -> None:
    """Write ``data`` to ``target`` only if ``target`` does not exist (atomic, durable)."""
    fd, tmp = tempfile.mkstemp(prefix=".tmp-", dir=target.parent)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.link(tmp, target)  # FileExistsError when another writer won
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp)
    _fsync_dir(target.parent)


def _parse_manifest(path: Path, serial: int) -> Manifest:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ManifestError(f"{path}: unreadable manifest: {exc}") from exc
    if not isinstance(data, dict) or set(data) != {"serial", "open", "restricted", "generation"}:
        raise ManifestError(f"{path}: needs exactly serial, open, restricted, generation")
    if data["serial"] != serial:
        raise ManifestError(f"{path}: serial {data['serial']!r} does not match its file name")
    for key in ("open", "restricted"):
        if not isinstance(data[key], str) or not SHA_RE.match(data[key]):
            raise ManifestError(f"{path}: {key} must be a full commit id")
    if type(data["generation"]) is not int or data["generation"] < 1:
        raise ManifestError(f"{path}: generation must be a positive integer")
    return Manifest(serial, data["open"], data["restricted"], data["generation"])


def manifests(state: Path) -> list[Manifest]:
    """Every manifest entry, oldest first."""
    folder = state / MANIFEST_DIR
    if not folder.is_dir():
        raise ManifestError(f"{state} has no {MANIFEST_DIR}/ (run `backlog-sync manifest init`)")
    found: list[Manifest] = []
    for path in folder.iterdir():
        match = MANIFEST_RE.match(path.name)
        if match:
            found.append(_parse_manifest(path, int(match.group(1))))
    return sorted(found, key=lambda m: m.serial)


def read_active(state: Path) -> Manifest:
    """The active manifest: the entry with the highest serial."""
    entries = manifests(state)
    if not entries:
        raise ManifestError(f"{state}/{MANIFEST_DIR} holds no manifest")
    return entries[-1]


def generation_dir(state: Path, generation: int) -> Path:
    return state / GENERATION_DIR / str(generation)


def generation_coverage(state: Path, generation: int) -> Path:
    """The coverage file of a published generation."""
    path = generation_dir(state, generation) / COVERAGE_NAME
    if not path.is_file():
        raise ManifestError(f"generation {generation} has no {COVERAGE_NAME} in {state}")
    return path


def generation_file(state: Path, generation: int, name: str) -> bytes | None:
    """The bytes of another file of a generation, or None when it has none."""
    path = generation_dir(state, generation) / name
    return path.read_bytes() if path.is_file() else None


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def write_generation(
    state: Path,
    coverage: bytes,
    carry_from: int | None = None,
    files: dict[str, bytes] | None = None,
) -> int:
    """Publish a new generation holding ``coverage``; return its number.

    ``files`` (for example ``bindings.tsv``) are written as given; other files of
    generation ``carry_from`` (for example a registry snapshot) are carried over unchanged.
    The directory is claimed with an exclusive ``mkdir``; it counts as a generation only
    once its coverage file is linked in, which is the last write.
    """
    root = state / GENERATION_DIR
    root.mkdir(parents=True, exist_ok=True)
    taken = [int(p.name) for p in root.iterdir() if GENERATION_RE.match(p.name)]
    number = max(taken, default=0) + 1
    while True:
        folder = root / str(number)
        try:
            folder.mkdir()
            break
        except FileExistsError:
            number += 1
    _fsync_dir(root)
    files = dict(files or {})
    if carry_from is not None:
        source = generation_dir(state, carry_from)
        for path in sorted(source.iterdir()):
            if path.is_file() and path.name != COVERAGE_NAME and not path.name.startswith("."):
                files.setdefault(path.name, path.read_bytes())
    for name, data in sorted(files.items()):
        if name == COVERAGE_NAME or "/" in name or name.startswith("."):
            raise ManifestError(f"{name!r} is not a generation file name")
        _publish(folder / name, data)
    _publish(folder / COVERAGE_NAME, coverage)
    return number


def advance(state: Path, expected: Manifest, open_rev: str, restricted_rev: str, generation: int):
    """Compare-and-swap the active manifest from ``expected`` to serial + 1.

    Raises :class:`CasConflict` when ``expected`` is no longer active, including when
    another writer creates the same serial between our check and our write.
    """
    current = read_active(state)
    if current != expected:
        raise CasConflict(f"active manifest is serial {current.serial}, not {expected.serial}")
    generation_coverage(state, generation)  # the generation must be durable first
    new = Manifest(expected.serial + 1, open_rev, restricted_rev, generation)
    target = state / MANIFEST_DIR / f"{new.serial:08d}.json"
    try:
        _publish(target, new.to_json().encode("utf-8"))
    except FileExistsError as exc:
        raise CasConflict(f"manifest serial {new.serial} was written by another writer") from exc
    return new


def init_state(
    state: Path,
    open_rev: str,
    restricted_rev: str,
    coverage: bytes,
    files: dict[str, bytes] | None = None,
) -> Manifest:
    """Create generation 1 and manifest serial 1 in an empty state directory."""
    folder = state / MANIFEST_DIR
    if folder.exists() and any(MANIFEST_RE.match(p.name) for p in folder.iterdir()):
        raise ManifestError(f"{state} already holds a manifest")
    folder.mkdir(parents=True, exist_ok=True)
    generation = write_generation(state, coverage, files=files)
    first = Manifest(1, open_rev, restricted_rev, generation)
    try:
        _publish(folder / f"{first.serial:08d}.json", first.to_json().encode("utf-8"))
    except FileExistsError as exc:
        raise CasConflict(f"{state} was initialised by another writer") from exc
    return first


def unnamed_generations(state: Path) -> list[Path]:
    """Generation directories no manifest names: leftovers of an interrupted landing."""
    named = {m.generation for m in manifests(state)}
    root = state / GENERATION_DIR
    if not root.is_dir():
        return []
    return sorted(
        (p for p in root.iterdir() if GENERATION_RE.match(p.name) and int(p.name) not in named),
        key=lambda p: int(p.name),
    )
