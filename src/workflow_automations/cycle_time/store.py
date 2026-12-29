"""Append-only landing store for cycle-time ingest: verbatim payloads in SQLite.

Ingest adapters (ADO updates, Gerrit changes and messages, pipeline runs, log
excerpts) write what the source returned here, unchanged; the normalizer reads
only from here, so a parser fix never needs a re-fetch.

Three append-only tables:

- ``run``: one ingest run of one source, with its parameters and facts such as the
  Gerrit version. A run is one transaction: it lands completely or not at all.
- ``payload``: one row per distinct payload of an object. Storing the same bytes
  for the same ``(source, kind, object_id)`` again adds no row.
- ``observation``: every fetch of an object, pointing at its payload. It records
  that the object was seen unchanged, which an open cycle's cutoff depends on.

The conventions follow ``ado_common.snapshot``: a schema name and version that are
checked on open, no overwrite of an existing file, and atomic writes. Triggers
refuse every UPDATE and DELETE, so the store only grows.

Payloads can name people (Gerrit accounts, reviewers); keep the store local. The
normalizer pseudonymizes before anything leaves this layer.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import tempfile
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO

SCHEMA = "workflow-automations/cycle-time-landing"
VERSION = 1
JSON = "application/json"
OCTETS = "application/octet-stream"
# Gerrit's REST API starts every JSON response with this line to defeat XSSI.
GERRIT_PREFIX = ")]}'\n"

_DDL = """
CREATE TABLE store_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE run (
    id INTEGER PRIMARY KEY CHECK (id > 0),
    source TEXT NOT NULL,
    started_at TEXT NOT NULL,
    params TEXT NOT NULL,
    meta TEXT NOT NULL
);
CREATE TABLE payload (
    id INTEGER PRIMARY KEY CHECK (id > 0),
    source TEXT NOT NULL,
    kind TEXT NOT NULL,
    object_id TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    content_type TEXT NOT NULL,
    body BLOB NOT NULL,
    first_run INTEGER NOT NULL REFERENCES run (id),
    UNIQUE (source, kind, object_id, sha256, content_type)
);
CREATE TABLE observation (
    id INTEGER PRIMARY KEY CHECK (id > 0),
    run_id INTEGER NOT NULL REFERENCES run (id),
    payload_id INTEGER NOT NULL REFERENCES payload (id),
    fetched_at TEXT NOT NULL,
    meta TEXT NOT NULL
);
CREATE INDEX observation_payload ON observation (payload_id, fetched_at);
"""
_TABLES = ("store_meta", "run", "payload", "observation")


class LandingError(ValueError):
    """A store file, call or value that does not follow the landing schema."""


@dataclass(frozen=True)
class RunInfo:
    id: int
    source: str
    started_at: str
    params: dict[str, Any]
    meta: dict[str, Any]


@dataclass(frozen=True)
class Record:
    """One observation of an object with the payload it returned."""

    source: str
    kind: str
    object_id: str
    fetched_at: str
    run_id: int
    content_type: str
    sha256: str
    body: bytes
    meta: dict[str, Any]

    def text(self) -> str:
        return self.body.decode("utf-8")

    def json(self) -> Any:
        """The body as JSON data; a Gerrit ``)]}'`` first line is skipped."""
        try:
            text = self.text()
        except UnicodeDecodeError as exc:
            raise LandingError(
                f"{self.source} {self.kind} {self.object_id} is not UTF-8: {exc}"
            ) from exc
        if text.startswith(GERRIT_PREFIX):
            text = text[len(GERRIT_PREFIX) :]
        try:
            return _decode(text)
        except json.JSONDecodeError as exc:
            raise LandingError(
                f"{self.source} {self.kind} {self.object_id} is not JSON: {exc}"
            ) from exc


class Run:
    """An open ingest run; add payloads with ``put`` or ``put_json``."""

    def __init__(self, store: LandingStore, run_id: int, source: str, started_at: str):
        self._store = store
        self.id = run_id
        self.source = source
        self.started_at = started_at
        self._open = True

    def put(
        self,
        kind: str,
        object_id: str | int,
        body: bytes,
        content_type: str = OCTETS,
        meta: Mapping[str, Any] | None = None,
        fetched_at: datetime | str | None = None,
    ) -> bool:
        """Land ``body`` byte for byte; True when it is a new payload of the object.

        Use it for raw HTTP bodies (a Gerrit response keeps its ``)]}'`` prefix) and
        log excerpts; per-fetch facts such as a log file's hash go in ``meta``.
        """
        if not (self._open and self._store._db.in_transaction):
            raise LandingError(f"run {self.id} has ended; land payloads inside its with block")
        if not isinstance(body, bytes | bytearray | memoryview):
            raise LandingError(f"payload of {kind} {object_id} must be bytes")
        body = bytes(body)
        kind = _name(kind, "kind")
        oid = _object_id(object_id)
        content_type = _media_type(content_type)
        when = self._store._now() if fetched_at is None else fetched_at
        stamp = utc_stamp(when)
        digest = hashlib.sha256(body).hexdigest()
        db = self._store._db
        row = db.execute(
            "SELECT id FROM payload WHERE source = ? AND kind = ? AND object_id = ?"
            " AND sha256 = ? AND content_type = ?",
            (self.source, kind, oid, digest, content_type),
        ).fetchone()
        new = row is None
        if new:
            payload_id = db.execute(
                "INSERT INTO payload"
                " (source, kind, object_id, sha256, content_type, body, first_run)"
                " VALUES (?, ?, ?, ?, ?, ?, ?)",
                (self.source, kind, oid, digest, content_type, body, self.id),
            ).lastrowid
        else:
            (payload_id,) = row
        db.execute(
            "INSERT INTO observation (run_id, payload_id, fetched_at, meta) VALUES (?, ?, ?, ?)",
            (self.id, payload_id, stamp, _canonical(meta or {}, "meta")),
        )
        return new

    def put_json(
        self,
        kind: str,
        object_id: str | int,
        value: Any,
        meta: Mapping[str, Any] | None = None,
        fetched_at: datetime | str | None = None,
    ) -> bool:
        """Land JSON data that arrived already parsed (an SDK object as a dict).

        It is stored as canonical JSON (sorted keys, no spaces), so the same data
        is the same payload whatever order the client gave the keys in.
        """
        body = _canonical(value, f"{kind} {object_id}").encode("utf-8")
        return self.put(kind, object_id, body, JSON, meta, fetched_at)


class LandingStore:
    """An open landing store file. Create it with ``create``, open it with ``open``."""

    def __init__(
        self,
        db: sqlite3.Connection,
        path: Path,
        clock: Callable[[], datetime],
        readonly: bool,
        item: int | None = None,
    ):
        self._db = db
        self.path = path
        self.readonly = readonly
        self._now = clock
        self._in_run = False
        self.item = item
        self._hidden: str | None = None  # known run IDs to hide, inside a snapshot

    def _visible(self, run_id: str) -> str:
        """SQL condition that hides the runs of another work item's refresh."""
        own = "" if self.item is None else f" AND json_extract(params, '$.item') <> {self.item}"
        query = f"SELECT id FROM run WHERE json_extract(params, '$.item') IS NOT NULL{own}"
        return f"{run_id} NOT IN ({query if self._hidden is None else self._hidden})"

    @classmethod
    def create(
        cls,
        path: Path,
        clock: Callable[[], datetime] | None = None,
        timeout: float = 30.0,
    ) -> LandingStore:
        """Create an empty store at ``path``; an existing file is never replaced.

        The schema is written to a sibling temp file that is then linked into place,
        so ``path`` either does not exist or is a complete, empty store. The file is
        readable by its owner only, because payloads can name people.
        """
        path = Path(path)
        if path.exists():
            raise FileExistsError(f"{path} exists; open it instead of creating it")
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
        os.close(fd)
        try:
            os.chmod(tmp, 0o600)
            db = sqlite3.connect(tmp, isolation_level=None)
            try:
                db.executescript(f"BEGIN;\n{_init_script()}\nCOMMIT;")
                # WAL lets a reader's snapshot and an ingest run proceed side by side.
                db.execute("PRAGMA journal_mode = WAL")
            finally:
                db.close()
            try:
                os.link(tmp, path)
            except FileExistsError:
                raise FileExistsError(f"{path} exists; open it instead of creating it") from None
        finally:
            os.unlink(tmp)
        return cls.open(path, clock=clock, timeout=timeout)

    @classmethod
    def open(
        cls,
        path: Path,
        readonly: bool = False,
        clock: Callable[[], datetime] | None = None,
        timeout: float = 30.0,
        item: int | None = None,
    ) -> LandingStore:
        """Open an existing store; ``LandingError`` if the file is not one.

        With ``item``, runs opened here are a refresh of that one work item: they carry
        ``item`` in their params, and only a store opened with the same ``item`` reads them.
        Everyone else would take such a partial run for a full landing.

        One writer at a time: a run holds the write lock until it ends, and another
        process waits up to ``timeout`` seconds for it. So fetch first and land after,
        or keep runs short. The connection belongs to the thread that opened it.
        """
        path = Path(path)
        if not path.is_file():
            raise FileNotFoundError(f"{path} does not exist; create the landing store first")
        mode = "ro" if readonly else "rw"
        db = sqlite3.connect(f"{path.resolve().as_uri()}?mode={mode}", uri=True, timeout=timeout)
        db.isolation_level = None
        try:
            meta = dict(db.execute("SELECT key, value FROM store_meta").fetchall())
        except sqlite3.DatabaseError as exc:
            db.close()
            raise LandingError(f"{path} is not a cycle-time landing store: {exc}") from exc
        if meta.get("schema") != SCHEMA:
            db.close()
            raise LandingError(f"{path} is not a cycle-time landing store: {meta.get('schema')!r}")
        user_version = db.execute("PRAGMA user_version").fetchone()[0]
        if meta.get("version") != str(VERSION) or user_version != VERSION:
            db.close()
            raise LandingError(
                f"{path} has landing store version {meta.get('version')}; this tool reads {VERSION}"
            )
        db.execute("PRAGMA foreign_keys = ON")
        # A REPLACE deletes the old row; this makes it fire the DELETE triggers.
        db.execute("PRAGMA recursive_triggers = ON")
        return cls(db, path, clock or _utc_now, readonly, None if item is None else int(item))

    def now(self) -> str:
        """The store's clock as a stamp, for facts older than the run that lands them."""
        return utc_stamp(self._now())

    def close(self) -> None:
        self._db.close()

    def __enter__(self) -> LandingStore:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    @contextmanager
    def run(
        self,
        source: str,
        params: Mapping[str, Any] | None = None,
        meta: Mapping[str, Any] | None = None,
    ) -> Iterator[Run]:
        """One ingest run of ``source`` as a single transaction.

        Leaving the block commits every payload together; an exception rolls the
        whole run back, so a failed fetch leaves the store as it was.
        """
        if self._in_run:
            raise LandingError("a run is already open on this store")
        source = _name(source, "source")
        params = dict(params or {})
        if self.item is not None:
            params["item"] = self.item
        params_text = _canonical(params, "params")
        meta_text = _canonical(meta or {}, "meta")
        if self.readonly:
            raise LandingError(f"{self.path} is open read-only; open it writable to land a run")
        run: Run | None = None
        try:
            self._db.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise LandingError(f"{self.path}: cannot start a run: {exc}") from exc
        self._in_run = True
        try:
            started = utc_stamp(self._now())
            run_id = self._db.execute(
                "INSERT INTO run (source, started_at, params, meta) VALUES (?, ?, ?, ?)",
                (source, started, params_text, meta_text),
            ).lastrowid
            run = Run(self, run_id, source, started)
            yield run
            self._db.execute("COMMIT")
        except BaseException:
            if self._db.in_transaction:
                self._db.execute("ROLLBACK")
            raise
        finally:
            if run is not None:
                run._open = False
            self._in_run = False

    @contextmanager
    def snapshot(self) -> Iterator[LandingStore]:
        """Read in one transaction, so every read sees the same committed state.

        Without it, a run another process commits between two reads (say, ADO then
        Gerrit) would show up in the second read only.
        """
        if self._in_run:
            raise LandingError("a run is open on this store")
        self._db.execute("BEGIN DEFERRED")
        try:
            # SQLite starts the read when the first statement runs.
            self._db.execute("SELECT COUNT(*) FROM run").fetchone()
            # Fixed for the snapshot; `history` is called once per build and log.
            hidden = self._db.execute(f"SELECT id FROM run WHERE NOT {self._visible('id')}")
            self._hidden = ", ".join(str(run_id) for (run_id,) in hidden)
            yield self
        finally:
            self._hidden = None
            self._db.execute("COMMIT")

    def runs(self, source: str | None = None) -> list[RunInfo]:
        """The runs this store reads (see ``open`` about ``item``), in order."""
        return self._runs(self._visible("id"), source)

    def _runs(self, where: str, source: str | None = None) -> list[RunInfo]:
        sql = f"SELECT id, source, started_at, params, meta FROM run WHERE {where}"
        args: tuple[Any, ...] = ()
        if source is not None:
            sql, args = sql + " AND source = ?", (source,)
        return [
            RunInfo(rid, src, started, _decode(params), _decode(meta))
            for rid, src, started, params, meta in self._db.execute(sql + " ORDER BY id", args)
        ]

    def last_landed(self, as_of: datetime | str | None = None) -> dict[str, str]:
        """Source → when it last landed anything (or ran and found nothing), at or before
        ``as_of``. A run's payloads can be stamped later than its start."""
        cutoff = "9999" if as_of is None else utc_stamp(as_of)
        rows = self._db.execute(
            "SELECT source, MAX(at) FROM ("
            " SELECT id, source, started_at AS at FROM run"
            " UNION ALL SELECT r.id, r.source, o.fetched_at FROM observation o"
            " JOIN run r ON r.id = o.run_id"
            f") WHERE at <= ? AND {self._visible('id')} GROUP BY source ORDER BY source",
            (cutoff,),
        )
        return dict(rows.fetchall())

    def history(self, source: str, kind: str, object_id: str | int) -> list[Record]:
        """Every observation of one object, oldest first."""
        return list(
            self._records(
                f"p.source = ? AND p.kind = ? AND p.object_id = ? AND {self._visible('o.run_id')}",
                (source, kind, _object_id(object_id)),
            )
        )

    def latest(self, source: str, kind: str, as_of: datetime | str | None = None) -> list[Record]:
        """Each object's last observation at or before ``as_of``, by ``object_id`` as text.

        Its ``fetched_at`` is when the object was last seen, even when the payload
        itself was first landed earlier.
        """
        cutoff = "" if as_of is None else " AND o2.fetched_at <= ?"
        args: tuple[Any, ...] = (source, kind)
        if as_of is not None:
            args = (*args, utc_stamp(as_of))
        # The last observation per object: none later, or equally late with a higher id.
        where = (
            "p.source = ? AND p.kind = ? AND o.id = ("
            " SELECT o2.id FROM observation o2 JOIN payload p2 ON p2.id = o2.payload_id"
            " WHERE p2.source = p.source AND p2.kind = p.kind AND p2.object_id = p.object_id"
            f"{cutoff} AND {self._visible('o2.run_id')}"
            " ORDER BY o2.fetched_at DESC, o2.id DESC LIMIT 1)"
        )
        return list(self._records(where, args))

    def dump(self, out: BinaryIO) -> None:
        """Write the whole store as JSON Lines in a fixed order, for diffs and tests.

        Refreshes of single work items are included.
        A header line, then each run, then each observation with its payload (UTF-8
        bodies as ``text``, others as hex). The same store always gives the same bytes.
        """
        lines: list[Any] = [{"schema": SCHEMA, "version": VERSION}]
        lines += [{"run": run.__dict__} for run in self._runs("1 = 1")]
        for record in self._records("1 = 1", ()):
            item = dict(record.__dict__)
            body = item.pop("body")
            try:
                item["text"] = body.decode("utf-8")
            except UnicodeDecodeError:
                item["hex"] = body.hex()
            lines.append({"observation": item})
        for line in lines:
            out.write(_canonical(line, "dump").encode("utf-8") + b"\n")

    def _records(self, where: str, args: tuple[Any, ...]) -> Iterator[Record]:
        sql = (
            "SELECT p.source, p.kind, p.object_id, o.fetched_at, o.run_id, p.content_type,"
            " p.sha256, p.body, o.meta FROM observation o JOIN payload p ON p.id = o.payload_id"
            f" WHERE {where} ORDER BY p.source, p.kind, p.object_id, o.fetched_at, o.id"
        )
        for row in self._db.execute(sql, args):
            *head, body, meta = row
            yield Record(*head, body=bytes(body), meta=_decode(meta))


def utc_stamp(value: datetime | str) -> str:
    """A time as fixed-width UTC text with microseconds, so text order is time order.

    A naive time or a string without a zone is refused, as in the cycle-time input.
    """
    if isinstance(value, str):
        text = value
        try:
            value = datetime.fromisoformat(text[:-1] + "+00:00" if text.endswith("Z") else text)
        except ValueError as exc:
            raise LandingError(f"time {text!r} is not ISO 8601") from exc
    if not isinstance(value, datetime):
        raise LandingError(f"time must be a datetime or ISO 8601 text, got {value!r}")
    if value.tzinfo is None or value.utcoffset() is None:
        raise LandingError(f"time {value.isoformat()} has no time zone")
    try:
        return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    except OverflowError as exc:
        raise LandingError(f"time {value.isoformat()} is out of range") from exc


def _init_script() -> str:
    triggers = [
        f"CREATE TRIGGER {table}_no_{event.lower()} BEFORE {event} ON {table}"
        " BEGIN SELECT RAISE(ABORT, 'landing store is append-only'); END;"
        for table in _TABLES
        for event in ("UPDATE", "DELETE")
    ]
    # INSERT OR REPLACE onto an existing row is a disguised update.
    for table, key in (("run", "id"), ("payload", "id"), ("observation", "id")):
        triggers.append(
            f"CREATE TRIGGER {table}_no_replace BEFORE INSERT ON {table}"
            f" WHEN EXISTS (SELECT 1 FROM {table} WHERE {key} = NEW.{key})"
            " BEGIN SELECT RAISE(ABORT, 'landing store is append-only'); END;"
        )
    triggers.append(
        "CREATE TRIGGER payload_no_replace_key BEFORE INSERT ON payload"
        " WHEN EXISTS (SELECT 1 FROM payload WHERE source = NEW.source AND kind = NEW.kind"
        " AND object_id = NEW.object_id AND sha256 = NEW.sha256"
        " AND content_type = NEW.content_type)"
        " BEGIN SELECT RAISE(ABORT, 'landing store is append-only'); END;"
    )
    triggers.append(
        "CREATE TRIGGER store_meta_no_replace BEFORE INSERT ON store_meta"
        " WHEN EXISTS (SELECT 1 FROM store_meta WHERE key = NEW.key)"
        " BEGIN SELECT RAISE(ABORT, 'landing store is append-only'); END;"
    )
    return "\n".join(
        [
            _DDL,
            *triggers,
            f"INSERT INTO store_meta (key, value) VALUES ('schema', '{SCHEMA}');",
            f"INSERT INTO store_meta (key, value) VALUES ('version', '{VERSION}');",
            f"PRAGMA user_version = {VERSION};",
        ]
    )


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _canonical(value: Any, where: str) -> str:
    try:
        text = json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
        )
        text.encode("utf-8")  # a lone surrogate passes dumps but has no UTF-8 form
    except (TypeError, ValueError) as exc:
        raise LandingError(f"{where} is not JSON data: {exc}") from exc
    return text


def _decode(text: str) -> Any:
    def refuse(constant: str) -> Any:
        raise LandingError(f"{constant} is not JSON data")

    return json.loads(text, parse_constant=refuse)


def _name(value: Any, where: str) -> str:
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        raise LandingError(f"{where} must be a non-empty string without outer spaces")
    return value


def _media_type(value: Any) -> str:
    # Parameters such as charset or api-version change between servers and API
    # versions while the bytes stay the same, so only the media type is kept.
    text = _name(value, "content_type").split(";", 1)[0].strip().lower()
    if not text:
        raise LandingError("content_type must name a media type")
    return text


def _object_id(value: Any) -> str:
    # bool is an int subclass; True is not an object ID.
    if type(value) is int:
        return str(value)
    return _name(value, "object_id")
