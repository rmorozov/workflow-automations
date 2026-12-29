"""Read-only export from a capture set to the open and restricted item trees (BS-002).

See docs/specs/backlog-sync.md "Export", "Item files" and "Typed edges". The export
reuses BS-009's resolution and identity registry (``capture.run_resolve``), then writes,
into the same private staging directory, both trees and the private records that make
them checkable:

- ``open/`` and ``restricted/``: item files at their layout paths, stubs at
  ``spec/stubs/<uid>.md``;
- ``coverage.tsv``: every reached item and reconciled edge in exactly one disposition or
  destination, in the format ``backlog-sync check --combined`` reads;
- ``export.tsv``: where each item went; ``fields.tsv``: per-field fidelity and the source
  and published digests.

Without a policy, tiers come from the item's Disclosure field (``Open`` or
``Restricted``; missing means ``--default-tier``, restricted unless set). With
``ExportOptions.policy`` the classification gate (BS-003, ``gate.py``) decides tiers,
scope, allowed fields, aliases and held-back items instead, and writes the review queue.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from workflow_automations.backlog_sync.capture import (
    SPEC_TYPES,
    EdgeClass,
    Record,
    Resolution,
)
from workflow_automations.backlog_sync.capture import tsv_cell as _cell
from workflow_automations.backlog_sync.check import PARENTS
from workflow_automations.backlog_sync.edges import KEY_ORDER, End, place
from workflow_automations.backlog_sync.gate import (
    FIELD_SOURCES,
    Decision,
    GateResult,
    run_gate,
    write_gate,
)
from workflow_automations.backlog_sync.html_md import (
    Converted,
    convert_html,
    convert_steps,
)
from workflow_automations.backlog_sync.identity import Registry
from workflow_automations.backlog_sync.model import FIELDS, SINGLE_LINK_KEYS
from workflow_automations.backlog_sync.policy import Policy

MANDATORY_PARENT = frozenset({"UserStory", "Requirement"})


@dataclass(frozen=True)
class ExportOptions:
    disclosure_field: str = "Custom.Disclosure"
    default_tier: str = "restricted"
    likec4_field: str = "Custom.LikeC4"
    withhold_kinds: frozenset[str] = frozenset()  # boundary edges of these kinds
    withhold_areas: tuple[str, ...] = ()  # boundary edges with an endpoint under these
    policy: Policy | None = None  # the classification gate replaces the four above
    decisions: dict[str, Decision] | None = None  # bound review decisions, by uid


@dataclass
class ExportResult:
    tiers: dict[str, str]  # uid -> tier of its full file
    held: dict[str, str]  # uid -> why it is held back
    edges: dict[str, tuple[str, str]]  # edge key -> (destination, detail)
    files: dict[str, str] = field(default_factory=dict)  # tree/path -> uid
    notes: list[str] = field(default_factory=list)
    gate: GateResult | None = None


@dataclass
class _Edge:
    kind: str
    source: int
    target: int
    destination: str
    detail: str


def _tier(record: Record, options: ExportOptions, notes: list[str]) -> str:
    value = record.fields.get(options.disclosure_field)
    if value is None or (isinstance(value, str) and not value.strip()):
        return options.default_tier
    text = str(value).strip().lower()
    if text in ("open", "restricted"):
        return text
    notes.append(f"#{record.ado_id}: Disclosure {value!r} is unknown; treated as restricted")
    return "restricted"


def _under(area: Any, prefixes: Iterable[str]) -> bool:
    if not isinstance(area, str):
        return False
    return any(area == p or area.startswith(p.rstrip("\\") + "\\") for p in prefixes)


def plan_export(
    resolution: Resolution, registry: Registry, options: ExportOptions
) -> tuple[ExportResult, dict[int, str], dict[int, str], list[_Edge]]:
    """Tiers, held-back items and final edge destinations; nothing is written."""
    notes: list[str] = []
    key = resolution.collection
    uid = {a: registry.bindings[(key, a)].uid for a in resolution.items}
    kind_of = {a: SPEC_TYPES.get(c.ado_type, c.ado_type) for a, c in resolution.items.items()}
    spec = {
        a
        for a, c in resolution.items.items()
        if c.disposition == "exported" and c.ado_type in SPEC_TYPES
    }
    gate = None
    withhold_kinds, withhold_areas = options.withhold_kinds, options.withhold_areas
    if options.policy is not None:
        gate = run_gate(
            resolution, registry, options.policy, options.decisions, options.likec4_field
        )
        tier = dict(gate.tiers)
        withhold_kinds, withhold_areas = gate.withhold_kinds, gate.withhold_areas
        notes.extend(gate.notes)
    else:
        tier = {a: _tier(resolution.records[a], options, notes) for a in sorted(spec)}
    edges = [_Edge(e.kind, e.source, e.target, e.destination, e.detail) for e in resolution.edges]
    parent_of: dict[int, _Edge] = {}
    for edge in edges:
        if edge.kind == "parent" and edge.source in spec:
            parent_of.setdefault(edge.source, edge)  # conflicts are already unresolved

    def boundary_withheld(edge: _Edge) -> bool:
        a, b = edge.source, edge.target
        if not (a in tier and b in tier and tier[a] != tier[b]):
            return False
        if edge.kind in withhold_kinds:
            return True
        areas = [resolution.records[x].fields.get("System.AreaPath") for x in (a, b)]
        return any(_under(area, withhold_areas) for area in areas)

    held: dict[int, str] = dict(gate.held) if gate is not None else {}
    hidden = gate.hidden if gate is not None else {}

    def shows_hidden(edge: _Edge, child: int, parent: int) -> bool:
        """Would the written parent edge, wherever placement puts it, name a hidden number?

        Decided here, before paths exist, with the same placement the writer uses: the
        child's path names the parent, and an open parent writing ``children`` would name
        a restricted child through its mirror stub.
        """
        ends = {a: End(uid[a], "", None if a in held else tier[a]) for a in (child, parent)}
        placement = place(edge.kind, ends[child], ends[parent])
        if placement is None:
            return False
        writer = child if placement.writer.uid == uid[child] else parent
        other = parent if writer == child else child
        return tier[writer] in hidden.get(other, ())

    changed = True
    while changed:
        changed = False
        for child in sorted(spec):
            if child in held:
                continue
            ctype = kind_of[child]
            edge = parent_of.get(child)
            allowed, required = PARENTS[ctype]
            reason = None
            if edge is None:
                if required:
                    reason = "no parent"
            elif edge.destination != "written":
                if required:
                    reason = f"parent edge is {edge.destination}"
            else:
                parent = edge.target
                ptype = kind_of[parent]
                if ptype not in allowed:
                    edge.destination, edge.detail = "withheld", f"a {ctype} has no {ptype} parent"
                    if required:
                        reason = f"parent {ptype} is not allowed"
                elif boundary_withheld(edge):
                    edge.destination, edge.detail = "withheld", "policy (tier boundary)"
                    if required:
                        reason = "mandatory parent edge withheld by policy"
                elif shows_hidden(edge, child, parent):
                    edge.destination, edge.detail = "withheld", "identifier under review"
                    if required:
                        reason = "parent edge would show an identifier under review"
                elif parent in held and tier.get(parent) == tier[child] and required:
                    reason = f"parent {registry.bindings[(key, parent)].number} is held back"
            if reason:
                held[child] = reason
                changed = True

    for edge in edges:
        if edge.destination == "written" and edge.kind != "parent" and boundary_withheld(edge):
            edge.destination, edge.detail = "withheld", "policy (tier boundary)"

    full = {a: tier[a] for a in spec if a not in held}
    result = ExportResult(
        tiers={uid[a]: t for a, t in full.items()},
        held={uid[a]: r for a, r in held.items()},
        edges={},
        notes=notes,
        gate=gate,
    )
    return result, uid, kind_of, edges


def _path(number: str, kind: str, parent: tuple[str, str] | None) -> str:
    if kind == "Epic":
        return f"spec/epics/{number}.md"
    if kind == "Feature":
        return f"spec/features/{number}/feature.md"
    if kind == "UserStory":
        return f"spec/scenarios/{number}/story.md"
    if kind == "TestCase":
        return f"test-cases/{number}.md"
    assert parent is not None, "a Requirement is written only with its parent"
    pnumber, ptype = parent
    folder = "features" if ptype == "Feature" else "scenarios"
    return f"spec/{folder}/{pnumber}/{number}.md"


def _dump(meta: dict[str, Any]) -> str:
    return yaml.safe_dump(meta, sort_keys=False, allow_unicode=True, width=10_000)


def _body(
    kind: str, record: Record, rendered: dict[str, Converted] | None
) -> tuple[str, dict[str, Converted]]:
    sections: list[str] = []
    converted: dict[str, Converted] = {}
    for name in ("Description", "AcceptanceCriteria", "Steps"):
        if name not in FIELDS[kind]:
            continue
        if rendered is not None:  # the gate's final text: allowlisted, aliased, redacted
            if name not in rendered:
                continue  # absent in ADO, or not on the policy's field allowlist: no marker
            result = rendered[name]
        else:
            ref = FIELD_SOURCES[name]
            if ref not in record.fields or record.fields[ref] is None:
                continue  # absent in ADO: no marker
            value = str(record.fields[ref])
            result = convert_steps(value) if name == "Steps" else convert_html(value)
        converted[name] = result
        text = f"<!-- field: {name} -->\n"
        if result.markdown:
            text += result.markdown + "\n"
        sections.append(text)
    return "\n".join(sections), converted


def write_export(
    staging: Path, resolution: Resolution, registry: Registry, options: ExportOptions
) -> ExportResult:
    """Write both trees and the private records into ``staging``."""
    result, uid, kind_of, edges = plan_export(resolution, registry, options)
    key = resolution.collection
    number = {a: registry.bindings[(key, a)].number for a in resolution.items}
    by_uid = {u: a for a, u in uid.items()}
    full = {by_uid[u]: t for u, t in result.tiers.items()}
    held = {by_uid[u]: r for u, r in result.held.items()}

    hidden = result.gate.hidden if result.gate is not None else {}

    def end(a: int) -> End:
        return End(uid[a], number[a], full.get(a))

    links: dict[int, list[tuple[str, int]]] = defaultdict(list)
    stubs: dict[str, dict[int, str]] = {"open": {}, "restricted": {}}  # tree -> ado -> kind
    parent_written: dict[int, int] = {}
    for edge in edges:
        if edge.destination != "written":
            continue
        placement = place(edge.kind, end(edge.source), end(edge.target))
        if placement is None:
            edge.destination = "withheld"
            edge.detail = f"{edge.detail}; no endpoint has a full file"
            continue
        writer, other = by_uid[placement.writer.uid], by_uid[placement.target.uid]
        tree = full[writer]
        if tree in hidden.get(other, ()):  # the link or its stub would show the number
            edge.destination = "withheld"
            edge.detail = f"{edge.detail}; identifier under review"
            continue
        links[writer].append((placement.key, other))
        if other in full and full[other] != tree:
            stubs["open"][other] = "mirror"
        elif other not in full:
            stubs[tree][other] = "reference"
        if edge.kind == "parent":
            parent_written[edge.source] = edge.target

    # A reference item no file mentions still needs its stub for the coverage contract;
    # it goes to the restricted tree, which no cloud reader sees.
    for a, item in resolution.items.items():
        is_reference = a in held or (item.disposition == "reference")
        if is_reference and a not in stubs["open"] and a not in stubs["restricted"]:
            if "restricted" not in hidden.get(a, ()):
                stubs["restricted"][a] = "reference"

    # Items whose Requirement path needs the parent's number and type.
    files: dict[str, str] = {}
    fields_rows: list[str] = []
    gate = result.gate
    for a in sorted(full, key=lambda x: uid[x]):
        record = gate.records[a] if gate is not None else resolution.records[a]
        rendered = gate.rendered[a] if gate is not None else None
        kind = kind_of[a]
        parent = parent_written.get(a)
        parent_info = (number[parent], kind_of[parent]) if parent is not None else None
        rel = _path(number[a], kind, parent_info)
        meta: dict[str, Any] = {
            "uid": uid[a],
            "number": number[a],
            "type": kind,
            "tier": full[a],
            "title": str(record.fields.get("System.Title") or number[a]),
        }
        likec4 = record.fields.get(options.likec4_field)
        if kind == "Feature" and isinstance(likec4, str) and likec4.strip():
            meta["likec4"] = [p for p in likec4.replace(",", ";").split(";") if p.strip()]
            meta["likec4"] = [p.strip() for p in meta["likec4"]]
        grouped: dict[str, list[str]] = defaultdict(list)
        for link_key, other in links.get(a, []):
            grouped[link_key].append(number[other])
        for link_key in KEY_ORDER:
            if link_key not in grouped:
                continue
            targets = sorted(grouped[link_key])
            if link_key in SINGLE_LINK_KEYS:
                meta[link_key] = f"[[{targets[0]}]]"
            else:
                meta[link_key] = [f"[[{t}]]" for t in targets]
        body, converted = _body(kind, record, rendered)
        text = "---\n" + _dump(meta) + "---\n" + body
        path = staging / full[a] / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        files[f"{full[a]}/{rel}"] = uid[a]
        for name, conv in converted.items():
            reasons = "; ".join(conv.reasons)
            fields_rows.append(
                f"{uid[a]}\t{name}\t{conv.fidelity}\t{conv.source_sha256}\t"
                f"{conv.published_sha256}\t{_cell(reasons)}"
            )

    for tree, entries in stubs.items():
        for a, stub in sorted(entries.items(), key=lambda kv: uid[kv[0]]):
            meta = {
                "uid": uid[a],
                "number": number[a],
                "type": kind_of[a],
                "stub": stub,
                "tier": "restricted" if stub == "mirror" else "withheld",
            }
            rel = f"spec/stubs/{uid[a]}.md"
            path = staging / tree / rel
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text("---\n" + _dump(meta) + "---\n", encoding="utf-8")
            files[f"{tree}/{rel}"] = uid[a]
    for tree in ("open", "restricted"):
        (staging / tree).mkdir(exist_ok=True)

    # Coverage: one row per item and per edge.
    rows = ["record\tkey\tdisposition\tdetail"]
    item_rows = []
    for a, item in resolution.items.items():
        if a in full:
            mirrored = full[a] == "restricted" and a in stubs["open"]
            disposition = "mirror" if mirrored else "exported"
            detail = f"{item.reason}; {full[a]}"
        elif a in held and (a in stubs["open"] or a in stubs["restricted"]):
            disposition, detail = "reference", f"held back: {held[a]}"
        elif a in held or (item.disposition == "reference" and a in hidden):
            # No file may show its number anywhere: nothing to point a stub at.
            why = held.get(a, item.reason)
            disposition, detail = "excluded", f"identifier under review; {why}"
        else:
            disposition, detail = item.disposition, item.reason
        item_rows.append(f"item\t{uid[a]}\t{disposition}\t{_cell(detail)}")
    edge_rows = []
    for edge in edges:
        a, b = uid[edge.source], uid[edge.target]
        if edge.kind == "related" and b < a:
            a, b = b, a
        edge_key = f"{edge.kind}:{a}:{b}"
        result.edges[edge_key] = (edge.destination, edge.detail)
        edge_rows.append(f"edge\t{edge_key}\t{edge.destination}\t{_cell(edge.detail)}")
    (staging / "coverage.tsv").write_text(
        "\n".join(rows + sorted(item_rows) + sorted(edge_rows)) + "\n", encoding="utf-8"
    )
    export_rows = ["uid\tnumber\ttype\tplacement\tpath"]
    for path_key, u in sorted(files.items()):
        a = by_uid[u]
        tree, rel = path_key.split("/", 1)
        placement = full.get(a, "stub") if not rel.startswith("spec/stubs/") else "stub"
        export_rows.append(f"{u}\t{number[a]}\t{kind_of[a]}\t{tree}:{placement}\t{rel}")
    (staging / "export.tsv").write_text("\n".join(export_rows) + "\n", encoding="utf-8")
    header = "uid\tfield\tfidelity\tsource_sha256\tpublished_sha256\treasons"
    (staging / "fields.tsv").write_text(
        "\n".join([header, *sorted(fields_rows)]) + "\n", encoding="utf-8"
    )
    summary = {
        "tiers": {t: sum(1 for v in full.values() if v == t) for t in ("open", "restricted")},
        "held": {uid[a]: r for a, r in sorted(held.items(), key=lambda kv: uid[kv[0]])},
        "notes": result.notes,
    }
    (staging / "export.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    if gate is not None and options.policy is not None:
        write_gate(staging, gate, options.policy, uid)
    result.files = files
    return result


def export_stage(options: ExportOptions) -> Callable[[Path, Resolution, Registry, list[str]], None]:
    """A ``run_resolve`` stage that writes the trees beside the resolve outputs."""

    def stage(staging: Path, resolution: Resolution, registry: Registry, notes: list[str]) -> None:
        result = write_export(staging, resolution, registry, options)
        notes.extend(result.notes)

    return stage


__all__ = ["EdgeClass", "ExportOptions", "ExportResult", "export_stage", "write_export"]
