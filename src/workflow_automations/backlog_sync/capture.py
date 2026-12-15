"""Capture set: several ADO snapshots read as one, offline (BS-009).

See docs/specs/backlog-sync.md "Capture set". A ``capture.yaml`` manifest names
``ado_common.snapshot`` files with roles (``spec`` or ``execution``) and digests. This
module verifies the digests, deduplicates work items by source identity with the
revision rule, applies the allowed traversal (roots, required ancestors, one hop of
typed links), reconciles link ends per pair, and classifies every reached item and every
reconciled edge into exactly one coverage disposition or destination. It never reads
or writes ADO; identities (uids and numbers) come from
:mod:`workflow_automations.backlog_sync.identity`.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import tempfile
from collections import defaultdict
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from workflow_automations.ado_common.snapshot import RawSnapshot, SnapshotError, load_snapshot
from workflow_automations.ado_common.workitem import relation_target_id, safe_int
from workflow_automations.backlog_sync.edges import REFERENCE_KINDS
from workflow_automations.backlog_sync.identity import (
    CommitConflict,
    Registry,
    RegistryStore,
    Sighting,
    bind,
    check_prefixes,
    uuid7,
)

ROLES = ("spec", "execution")

# ADO work item type -> item type of the system model. Tasks and Bugs are execution items:
# they stay in ADO and never become item files or stubs.
SPEC_TYPES = {
    "Epic": "Epic",
    "Feature": "Feature",
    "User Story": "UserStory",
    "Requirement": "Requirement",
    "Test Case": "TestCase",
}
EXECUTION_TYPES = frozenset({"Task", "Bug"})

SINGLE_KINDS = frozenset({"parent"})  # an item has at most one


class CaptureError(ValueError):
    """The capture set cannot be read as one consistent input; nothing is written."""


@dataclass(frozen=True)
class CaptureEntry:
    """One capture named by the manifest."""

    id: str
    role: str
    query_id: str
    path: Path
    sha256: str
    captured_at: str


@dataclass(frozen=True)
class Manifest:
    """A parsed ``capture.yaml``."""

    path: Path
    collection: str
    project: str
    captures: tuple[CaptureEntry, ...]
    number_field: str | None = None
    number_prefixes: dict[str, str] = field(default_factory=dict)
    link_hops: int = 1


def _norm_url(url: str) -> str:
    return url.rstrip("/")


def load_manifest(path: Path) -> Manifest:
    """Read and validate ``capture.yaml``; capture files are relative to it."""
    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
        raise CaptureError(f"{path}: cannot read capture manifest: {exc}") from exc
    if not isinstance(doc, dict):
        raise CaptureError(f"{path}: the manifest is not a mapping")

    def text(key: str, where: dict[str, Any], label: str) -> str:
        value = where.get(key)
        if not isinstance(value, str) or not value.strip():
            raise CaptureError(f"{path}: {label}`{key}` must be a non-empty string")
        return value

    traversal = doc.get("traversal", {}) or {}
    if not isinstance(traversal, dict):
        raise CaptureError(f"{path}: `traversal` must be a mapping")
    hops = traversal.get("link_hops", 1)
    if hops != 1:
        raise CaptureError(f"{path}: only `link_hops: 1` is supported, got {hops!r}")
    ancestors = traversal.get("ancestors", "required")
    if ancestors != "required":
        raise CaptureError(f"{path}: only `ancestors: required` is supported")

    prefixes = doc.get("number_prefixes", {}) or {}
    if not isinstance(prefixes, dict) or not all(
        isinstance(k, str) and k in SPEC_TYPES.values() and isinstance(v, str) and v
        for k, v in prefixes.items()
    ):
        raise CaptureError(
            f"{path}: `number_prefixes` maps item types ({', '.join(SPEC_TYPES.values())}) "
            "to prefixes"
        )
    bad_prefixes = check_prefixes(prefixes)
    if bad_prefixes:
        raise CaptureError(f"{path}: " + "; ".join(bad_prefixes))
    number_field = doc.get("number_field")
    if number_field is not None and not isinstance(number_field, str):
        raise CaptureError(f"{path}: `number_field` must be a field reference name")

    raw = doc.get("captures")
    if not isinstance(raw, list) or not raw:
        raise CaptureError(f"{path}: `captures` must be a non-empty list")
    entries: list[CaptureEntry] = []
    seen: set[str] = set()
    for i, entry in enumerate(raw):
        if not isinstance(entry, dict):
            raise CaptureError(f"{path}: captures[{i}] must be a mapping")
        label = f"captures[{i}]."
        cid = text("id", entry, label)
        if cid in seen:
            raise CaptureError(f"{path}: capture id {cid!r} appears twice")
        seen.add(cid)
        role = text("role", entry, label)
        if role not in ROLES:
            raise CaptureError(f"{path}: capture {cid}: role must be one of {', '.join(ROLES)}")
        digest = text("sha256", entry, label).lower()
        if len(digest) != 64 or any(c not in "0123456789abcdef" for c in digest):
            raise CaptureError(f"{path}: capture {cid}: `sha256` must be 64 hex digits")
        entries.append(
            CaptureEntry(
                id=cid,
                role=role,
                query_id=text("query_id", entry, label),
                path=(path.parent / text("file", entry, label)),
                sha256=digest,
                captured_at=text("captured_at", entry, label),
            )
        )
    return Manifest(
        path=path,
        collection=_norm_url(text("collection", doc, "")),
        project=text("project", doc, ""),
        captures=tuple(entries),
        number_field=number_field,
        number_prefixes=dict(prefixes),
        link_hops=hops,
    )


def file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def load_captures(manifest: Manifest) -> list[tuple[CaptureEntry, RawSnapshot]]:
    """Verify every digest and source, then load the snapshots.

    Returned in a canonical order (``captured_at``, then id), never manifest order, so
    the result does not depend on how the manifest lists them.
    """
    loaded: list[tuple[CaptureEntry, RawSnapshot]] = []
    for entry in manifest.captures:
        try:
            actual = file_sha256(entry.path)
        except OSError as exc:
            raise CaptureError(f"capture {entry.id}: cannot read {entry.path}: {exc}") from exc
        if actual != entry.sha256:
            raise CaptureError(
                f"capture {entry.id}: digest mismatch for {entry.path.name} "
                f"(manifest {entry.sha256[:12]}…, file {actual[:12]}…)"
            )
        try:
            snapshot = load_snapshot(entry.path)
        except SnapshotError as exc:
            raise CaptureError(f"capture {entry.id}: {exc}") from exc
        source_url = _norm_url(snapshot.source.get("base_url", ""))
        if source_url != manifest.collection:
            raise CaptureError(
                f"capture {entry.id}: collection {source_url!r} is not the manifest's "
                f"{manifest.collection!r}"
            )
        if snapshot.source.get("project", manifest.project) != manifest.project:
            raise CaptureError(f"capture {entry.id}: project is not {manifest.project!r}")
        query = snapshot.source.get("query_id")
        if query is not None and query != entry.query_id:
            raise CaptureError(f"capture {entry.id}: query {query!r} is not {entry.query_id!r}")
        loaded.append((entry, snapshot))
    loaded.sort(key=lambda pair: (pair[0].captured_at, pair[0].id))
    return loaded


@dataclass
class Record:
    """The winning revision of one work item, and where it came from."""

    ado_id: int
    rev: int
    fields: dict[str, Any]
    relations: list[dict[str, Any]]
    capture: str
    seen_in: list[str]

    @property
    def ado_type(self) -> str:
        value = self.fields.get("System.WorkItemType")
        return value if isinstance(value, str) else ""


@dataclass(frozen=True)
class RevisionChange:
    """An item whose captures hold different revisions: the highest wins."""

    ado_id: int
    revisions: tuple[tuple[str, int], ...]  # (capture id, System.Rev)
    winner: str


@dataclass(frozen=True)
class ItemClass:
    """Coverage classification of one reached work item."""

    ado_id: int
    ado_type: str
    disposition: str  # exported, reference, execution, excluded, unresolved
    reason: str
    rev: int | None


@dataclass(frozen=True)
class EdgeClass:
    """Coverage classification of one reconciled edge, by ADO IDs."""

    kind: str
    source: int  # canonical "from" end
    target: int  # canonical "to" end
    destination: str  # written, execution, withheld, excluded, unresolved
    detail: str  # agreed, one-sided, or why it is unresolved


@dataclass
class Resolution:
    """The capture set read as one: records, classifications and the run report."""

    collection: str
    records: dict[int, Record]
    items: dict[int, ItemClass]
    edges: list[EdgeClass]
    changes: list[RevisionChange]
    first_seen: dict[int, str]
    last_seen: dict[int, str]
    source_numbers: dict[int, str]
    ignored_links: int = 0

    @property
    def blocks(self) -> list[str]:
        """Why a baseline built from this run may not be published."""
        reasons = [
            f"item {c.ado_id}: {c.reason}"
            for c in sorted(self.items.values(), key=lambda c: c.ado_id)
            if c.disposition == "unresolved"
        ]
        reasons += [
            f"edge {e.kind}:{e.source}:{e.target}: {e.detail}"
            for e in self.edges
            if e.destination == "unresolved"
        ]
        return reasons


def _content_key(item: dict[str, Any]) -> str:
    relations = sorted(json.dumps(r, sort_keys=True, ensure_ascii=False) for r in item["relations"])
    return json.dumps(
        {"fields": item["fields"], "relations": relations}, sort_keys=True, ensure_ascii=False
    )


def deduplicate(
    captures: list[tuple[CaptureEntry, RawSnapshot]],
) -> tuple[dict[int, Record], list[RevisionChange]]:
    """One record per work item: the highest ``System.Rev`` wins.

    Equal revisions with different content are an error. Captures arrive in canonical
    order, and the choice depends only on revisions, so load order never matters.
    """
    seen: dict[int, list[tuple[str, int, dict[str, Any]]]] = defaultdict(list)
    for entry, snapshot in captures:
        for item in snapshot.items:
            rev = safe_int(item["fields"].get("System.Rev"))
            if rev is None:
                raise CaptureError(
                    f"capture {entry.id}: work item {item['id']} has no integer System.Rev"
                )
            seen[item["id"]].append((entry.id, rev, item))
    records: dict[int, Record] = {}
    changes: list[RevisionChange] = []
    for ado_id in sorted(seen):
        observed = seen[ado_id]
        top = max(rev for _, rev, _ in observed)
        winners = [(cid, item) for cid, rev, item in observed if rev == top]
        contents = {_content_key(item) for _, item in winners}
        if len(contents) > 1:
            names = ", ".join(cid for cid, _ in winners)
            raise CaptureError(
                f"work item {ado_id} has revision {top} with different content in {names}"
            )
        winner_capture, item = winners[0]
        revisions = tuple(sorted({(cid, rev) for cid, rev, _ in observed}))
        if len({rev for _, rev in revisions}) > 1:
            changes.append(RevisionChange(ado_id, revisions, winner_capture))
        records[ado_id] = Record(
            ado_id=ado_id,
            rev=top,
            fields=dict(item["fields"]),
            relations=list(item["relations"]),
            capture=winner_capture,
            seen_in=sorted({cid for cid, _, _ in observed}),
        )
    return records, changes


Observation = tuple[str, int, int]  # (kind, from, to) by ADO ID; related sorted


def observations(record: Record) -> tuple[set[Observation], int]:
    """Canonical edges a record reports, and how many relations were not typed links."""
    found: set[Observation] = set()
    ignored = 0
    for rel in record.relations:
        target = relation_target_id(rel.get("url"))
        mapping = REFERENCE_KINDS.get(rel.get("rel") or "")
        if target is None or mapping is None or target == record.ado_id:
            if target is not None:
                ignored += 1
            continue
        kind, reporter_is_from = mapping
        if kind == "related":
            a, b = sorted((record.ado_id, target))
            found.add(("related", a, b))
        elif reporter_is_from:
            found.add((kind, record.ado_id, target))
        else:
            found.add((kind, target, record.ado_id))
    return found, ignored


def resolve_captures(manifest: Manifest) -> Resolution:
    """Read the capture set as one and classify every reached item and edge."""
    captures = load_captures(manifest)
    records, changes = deduplicate(captures)

    spec_roots: set[int] = set()
    execution_roots: set[int] = set()
    omitted: set[int] = set()
    linked: dict[int, dict[str, Any]] = {}
    first_seen: dict[int, str] = {}
    last_seen: dict[int, str] = {}
    for entry, snapshot in captures:  # canonical order: first is earliest
        (spec_roots if entry.role == "spec" else execution_roots).update(snapshot.roots)
        omitted.update(snapshot.omitted)
        for ado_id, fields in snapshot.linked.items():
            linked.setdefault(ado_id, dict(fields))
        for ado_id in [*snapshot.item_ids, *snapshot.roots]:
            first_seen.setdefault(ado_id, entry.id)
            last_seen[ado_id] = entry.id

    reports: dict[int, set[Observation]] = {}
    ignored = 0
    for ado_id, record in records.items():
        reports[ado_id], skipped = observations(record)
        ignored += skipped

    def ado_type(ado_id: int) -> str:
        if ado_id in records:
            return records[ado_id].ado_type
        value = linked.get(ado_id, {}).get("System.WorkItemType")
        return value if isinstance(value, str) else ""

    items: dict[int, ItemClass] = {}

    def classify(ado_id: int, reason: str, full: bool) -> None:
        """``full`` items (roots, required ancestors) are exported when they are spec types."""
        if ado_id in items:
            return
        rev = records[ado_id].rev if ado_id in records else None
        kind = ado_type(ado_id)
        if ado_id not in records and not kind:
            why = "inaccessible (omitted by ADO)" if ado_id in omitted else "not captured"
            items[ado_id] = ItemClass(ado_id, "", "unresolved", f"{reason}, {why}", None)
        elif kind in EXECUTION_TYPES:
            items[ado_id] = ItemClass(ado_id, kind, "execution", reason, rev)
        elif kind not in SPEC_TYPES:
            items[ado_id] = ItemClass(ado_id, kind, "excluded", f"type {kind!r}", rev)
        elif full and ado_id in records:
            items[ado_id] = ItemClass(ado_id, kind, "exported", reason, rev)
        else:
            items[ado_id] = ItemClass(ado_id, kind, "reference", reason, rev)

    for ado_id in sorted(spec_roots):
        classify(ado_id, "root", full=True)

    # Required ancestors: the parent each item's own revision reports, upward.
    def reported_parents(ado_id: int) -> list[int]:
        return sorted(t for k, f, t in reports.get(ado_id, ()) if k == "parent" and f == ado_id)

    frontier = sorted(i for i in spec_roots if items[i].disposition == "exported")
    while frontier:
        nxt: list[int] = []
        for child in frontier:
            for parent in reported_parents(child):
                if parent in items:
                    continue
                classify(parent, f"ancestor of {child}", full=True)
                if items[parent].disposition == "exported":
                    nxt.append(parent)
        frontier = sorted(nxt)

    # Role boundary: an execution capture seeds only execution items. A spec-type root
    # there never widens spec scope; it counts only if the spec policy reaches it.
    stray: list[int] = []
    for ado_id in sorted(execution_roots):
        if ado_id in items:
            continue
        if ado_type(ado_id) in EXECUTION_TYPES or not ado_type(ado_id):
            # An execution type, or no type known at all (an omitted or uncaptured root may
            # be an inaccessible Task or Bug): classify makes the latter `unresolved`.
            classify(ado_id, "execution root", full=True)
        else:
            stray.append(ado_id)

    core = {i for i, c in items.items() if c.disposition in ("exported", "execution")}

    # Every observation that touches the core, from either end, and its reporters.
    reporters: dict[Observation, set[int]] = defaultdict(set)
    for reporter, found in reports.items():
        for obs in found:
            if obs[1] in core or obs[2] in core:
                reporters[obs].add(reporter)
    for _kind, a, b in sorted(reporters):
        for end in (a, b):
            classify(end, "neighbour", full=False)  # one hop: never a full item

    for ado_id in stray:
        if ado_id not in items:
            kind = ado_type(ado_id) or "unknown"
            rev = records[ado_id].rev if ado_id in records else None
            items[ado_id] = ItemClass(
                ado_id, ado_type(ado_id), "excluded", f"{kind} root of an execution capture", rev
            )

    # Single-valued kinds: a child reported under two parents is unresolved as a whole.
    conflicted: set[Observation] = set()
    by_child: dict[tuple[str, int], list[Observation]] = defaultdict(list)
    for obs in reporters:
        if obs[0] in SINGLE_KINDS:
            by_child[(obs[0], obs[1])].append(obs)
    for group in by_child.values():
        if len(group) > 1:
            conflicted.update(group)

    edges: list[EdgeClass] = []
    for obs in sorted(reporters):
        kind, a, b = obs
        full_ends = [end for end in (a, b) if end in records]
        silent = [end for end in full_ends if obs not in reports[end]]
        if obs in conflicted:
            parents = sorted(o[2] for o in by_child[(kind, a)])
            status, ok = f"{a} is reported under parents {', '.join(map(str, parents))}", False
        elif silent:
            status = (
                f"ends disagree: reported by {', '.join(map(str, sorted(reporters[obs])))}, "
                f"not by {', '.join(map(str, silent))}"
            )
            ok = False
        elif len(full_ends) == 2:
            status, ok = "agreed", True
        else:
            status, ok = "one-sided", True
        dispositions = {items[a].disposition, items[b].disposition}
        if not ok:
            destination = "unresolved"
        elif "execution" in dispositions:
            destination = "execution"
        elif "excluded" in dispositions:
            destination, status = "excluded", f"{status}; an endpoint is excluded"
        elif "unresolved" in dispositions:
            destination, status = "unresolved", f"{status}; an endpoint is unresolved"
        elif "exported" in dispositions:
            destination = "written"
        else:
            destination, status = "withheld", f"{status}; no endpoint has a full file"
        edges.append(EdgeClass(kind, a, b, destination, status))

    source_numbers: dict[int, str] = {}
    if manifest.number_field:
        for ado_id in items:
            fields = records[ado_id].fields if ado_id in records else linked.get(ado_id, {})
            value = fields.get(manifest.number_field)
            if isinstance(value, str) and value.strip():
                source_numbers[ado_id] = value.strip()

    return Resolution(
        collection=manifest.collection,
        records=records,
        items=items,
        edges=edges,
        changes=changes,
        first_seen=first_seen,
        last_seen=last_seen,
        source_numbers=source_numbers,
        ignored_links=ignored,
    )


# --- one run: resolve, bind identities, stage, commit, expose -------------------------


@dataclass
class RunResult:
    """What a committed run produced."""

    out: Path
    registry_version: int
    resolution: Resolution
    attempts: int
    notes: list[str]

    @property
    def blocked(self) -> bool:
        return bool(self.resolution.blocks)


def sightings(resolution: Resolution) -> list[Sighting]:
    """Every reached item is registered, held-back, stub and execution items included."""
    found = []
    for ado_id, item in sorted(resolution.items.items()):
        found.append(
            Sighting(
                collection=resolution.collection,
                ado_id=ado_id,
                item_type=SPEC_TYPES.get(item.ado_type),
                source_number=resolution.source_numbers.get(ado_id),
                first_seen=resolution.first_seen.get(ado_id, ""),
                last_seen=resolution.last_seen.get(ado_id, ""),
            )
        )
    return found


def coverage_text(resolution: Resolution, registry: Registry) -> str:
    """``coverage.tsv`` by uid, in the format ``backlog-sync check --combined`` reads."""
    uid_of = {ado: registry.bindings[(resolution.collection, ado)].uid for ado in resolution.items}
    lines = ["record\tkey\tdisposition\tdetail"]
    for ado_id, item in sorted(resolution.items.items(), key=lambda kv: uid_of[kv[0]]):
        lines.append(f"item\t{uid_of[ado_id]}\t{item.disposition}\t{_cell(item.reason)}")
    rows = []
    for edge in resolution.edges:
        a, b = uid_of[edge.source], uid_of[edge.target]
        if edge.kind == "related" and b < a:
            a, b = b, a
        rows.append(f"edge\t{edge.kind}:{a}:{b}\t{edge.destination}\t{_cell(edge.detail)}")
    return "\n".join(lines + sorted(rows)) + "\n"


def items_text(resolution: Resolution, registry: Registry) -> str:
    """Private resolved item set: identity, type, disposition and winning revision."""
    lines = ["uid\tnumber\ttype\tdisposition\tado_id\trev\tcapture\treason"]
    rows = []
    for ado_id, item in resolution.items.items():
        b = registry.bindings[(resolution.collection, ado_id)]
        record = resolution.records.get(ado_id)
        kind = SPEC_TYPES.get(item.ado_type, item.ado_type)
        rev = "" if item.rev is None else str(item.rev)
        capture = record.capture if record else ""
        rows.append(
            f"{b.uid}\t{b.number}\t{kind}\t{item.disposition}\t{ado_id}\t{rev}\t{capture}\t"
            f"{_cell(item.reason)}"
        )
    return "\n".join(lines + sorted(rows)) + "\n"


# Tab and every character str.splitlines() breaks on (CR, CRLF, LF, VT, FF, ...).
_CELL_BREAKS = re.compile("\r\n|[\t\n\r\v\f\x1c-\x1e\x85\u2028\u2029]")


def tsv_cell(text: str) -> str:
    """One TSV cell on one line: tabs and line breaks become single spaces."""
    return _CELL_BREAKS.sub(" ", text)


_cell = tsv_cell


def run_resolve(
    manifest: Manifest,
    store: RegistryStore,
    out: Path,
    mint: Callable[[], str] = uuid7,
    attempts: int = 3,
    before_commit: Callable[[int], None] | None = None,
    stage: Callable[[Path, Resolution, Registry, list[str]], None] | None = None,
    overwrite: bool = False,
    protected: Sequence[Path] = (),
) -> RunResult:
    """Resolve the capture set, bind identities and commit, then expose the outputs.

    Outputs are staged in a private sibling directory. The registry is committed from
    the version this attempt read to the next one; on a conflict the staging directory
    is discarded and the attempt reloads and recomputes. Only after a commit is the
    staging directory moved to ``out`` and ``manifest.json``, tied to the committed
    registry version, written last. ``out`` must be missing or empty unless
    ``overwrite`` is set; it may never hold the manifest, a capture, the registry or any
    ``protected`` path (a stage's own inputs: policy, alias tables, decisions).
    ``stage(dir, resolution, registry, notes)`` writes further files (or replaces these)
    into the staging directory before the commit. ``before_commit(attempt)`` is a test
    hook.
    """
    if out.exists() and not out.is_dir():
        raise CaptureError(f"{out} exists and is not a directory")
    if out.exists() and any(out.iterdir()) and not overwrite:
        raise CaptureError(f"{out} exists and is not an empty directory (use --overwrite)")
    target = out.resolve()
    inputs = [manifest.path, store.path, *(e.path for e in manifest.captures), *protected]
    for path in inputs:
        if path.resolve().is_relative_to(target):
            raise CaptureError(f"{out} holds the input {path}; choose another output directory")
    resolution = resolve_captures(manifest)
    for attempt in range(1, attempts + 1):
        registry = store.load()
        bound, notes = bind(registry, sightings(resolution), manifest.number_prefixes, mint)
        out.parent.mkdir(parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=f".{out.name}.staging-", dir=out.parent))
        try:
            (staging / "coverage.tsv").write_text(
                coverage_text(resolution, bound), encoding="utf-8"
            )
            (staging / "items.tsv").write_text(items_text(resolution, bound), encoding="utf-8")
            report = _report(resolution, notes)
            (staging / "report.json").write_text(
                json.dumps(report, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
            if stage is not None:
                stage(staging, resolution, bound, notes)
            if before_commit is not None:
                before_commit(attempt)
            try:
                committed = store.commit(bound, registry.version)
            except CommitConflict:
                shutil.rmtree(staging)
                continue
            _expose(staging, out, overwrite, committed.version)
        finally:
            if staging.exists():
                shutil.rmtree(staging)
        exposed = {
            "registry_version": committed.version,
            "collection": manifest.collection,
            "project": manifest.project,
            "captures": [
                {"id": e.id, "role": e.role, "query_id": e.query_id, "sha256": e.sha256}
                for e in sorted(manifest.captures, key=lambda e: (e.captured_at, e.id))
            ],
            "blocked": bool(resolution.blocks),
        }
        (out / "manifest.json").write_text(
            json.dumps(exposed, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
        )
        return RunResult(out, committed.version, resolution, attempt, notes)
    raise CaptureError(f"registry kept moving; gave up after {attempts} attempts")


def _expose(staging: Path, out: Path, overwrite: bool, version: int) -> None:
    """Move the staged outputs to ``out``.

    Without ``overwrite`` this is one rename, which the kernel refuses when ``out`` has
    gained content since the start of the run: a competing output is never moved or
    removed. With ``overwrite`` the old directory is set aside first and removed only
    once the new outputs are in place.
    """
    committed = f"registry version {version} is committed; rerun to expose the outputs"
    if not overwrite:
        try:
            os.rename(staging, out)  # replaces only a missing or empty directory
        except OSError as exc:
            raise CaptureError(
                f"{out} gained content during the run and was left untouched ({committed}, "
                "into another directory or with --overwrite)"
            ) from exc
        return
    if not out.exists():
        os.rename(staging, out)
        return
    old = Path(tempfile.mkdtemp(prefix=f".{out.name}.old-", dir=out.parent))
    os.replace(out, old / "out")
    try:
        os.rename(staging, out)
    except OSError as exc:
        raise CaptureError(
            f"{out} was recreated during the run; the previous outputs are kept at "
            f"{old / 'out'} ({committed})"
        ) from exc
    shutil.rmtree(old)


def _report(resolution: Resolution, notes: list[str]) -> dict[str, Any]:
    counts: dict[str, int] = defaultdict(int)
    for item in resolution.items.values():
        counts[f"item {item.disposition}"] += 1
    for edge in resolution.edges:
        counts[f"edge {edge.destination}"] += 1
    return {
        "counts": dict(sorted(counts.items())),
        "revision_changes": [
            {"ado_id": c.ado_id, "revisions": [list(r) for r in c.revisions], "winner": c.winner}
            for c in resolution.changes
        ],
        "one_sided": sorted(
            f"{e.kind}:{e.source}:{e.target}" for e in resolution.edges if e.detail == "one-sided"
        ),
        "publication_blocks": resolution.blocks,
        "notes": notes,
        "ignored_links": resolution.ignored_links,
    }
