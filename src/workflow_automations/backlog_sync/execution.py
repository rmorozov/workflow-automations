"""Internal execution view and unmapped triage report (BS-016).

See docs/specs/backlog-sync.md "Item files" (Execution stays in ADO). Tasks and Bugs stay
in ADO and never become item files. This module reads the same capture set as
``backlog-sync resolve`` (BS-009), uses only the items it classes ``execution`` and the
edges it routes to the execution view (plus unresolved edges with an execution end), and
writes a private view keyed by uid: state, assignee, iteration, planning parent, linked
SRS criteria, observed product and build, expected criterion and per-release fixes.
Items with no SRS link are ``unmapped`` and get a triage owner.

BS-022 adds ``spec_items.tsv`` (every Feature, User Story and Requirement in the
captures, with its ADO ID, parent, Feature and tier, never its title) and a ``tier``
column in ``view.tsv``, both from the classification gate's own rules when a gate policy
is given. A Task or Bug takes the stricter of its own tier and those of its linked SRS,
and an empty tier when a gate rule matches its title. Readers treat empty as restricted.

The view is internal: it is written only into a private directory outside any item tree
(never next to ``spec/``, ``test-cases/`` or ``products.yaml``), and none of its file
names is in the publisher's allowlist. It reads the identity registry and never commits
it: every reached item must already be bound by a ``resolve`` run on the same capture set.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from workflow_automations.backlog_sync.capture import Manifest, Resolution, resolve_captures
from workflow_automations.backlog_sync.gate import disclosure_tier, title_hits
from workflow_automations.backlog_sync.identity import Registry
from workflow_automations.backlog_sync.model import NUMBER_RE
from workflow_automations.backlog_sync.policy import Policy as GatePolicy

SRS_TYPE = "Requirement"
FEATURE_TYPE = "Feature"
STORY_TYPE = "User Story"
SPEC_ITEM_TYPES = (FEATURE_TYPE, STORY_TYPE, SRS_TYPE)
EXPECTED_RE = re.compile(rf"^({NUMBER_RE.pattern[1:-1]})\s*(?:#|\s)\s*(AC-[1-9]\d*)$")
DEFAULT_BUILD_FIELD = "Microsoft.VSTS.Build.FoundIn"

# Everything the view writes. None of these is a publishable path (``spec/**``,
# ``test-cases/**``, ``spec/elements/**``, ``products.yaml``); the publisher (BS-011)
# copies only its allowlist, so it never copies these.
VIEW_FILES = (
    "view.tsv",
    "by_srs.tsv",
    "links.tsv",
    "unmapped.tsv",
    "spec_items.tsv",
    "manifest.json",
)
# Entries that mark a directory as an item tree root; the view never goes inside one.
TREE_MARKERS = ("spec", "test-cases", "products.yaml")

VIEW_COLUMNS = (
    "uid",
    "ado_id",
    "type",
    "status",
    "state",
    "reason",
    "assignee",
    "iteration",
    "area",
    "planning_parent",
    "srs",
    "triage_owner",
    "product",
    "build",
    "expected",
    "fixes",
    "rev",
    "notes",
    "tier",
)
SPEC_ITEM_COLUMNS = (
    "uid",
    "ado_id",
    "number",
    "type",
    "parent_uid",
    "feature_uid",
    "area",
    "tier",
)
BY_SRS_COLUMNS = (
    "srs_uid",
    "srs_number",
    "item_uid",
    "item_type",
    "state",
    "kind",
    "direction",
    "criteria",
    "destination",
    "detail",
)
LINK_COLUMNS = (
    "item_uid",
    "kind",
    "direction",
    "other_uid",
    "other_number",
    "other_type",
    "other_disposition",
    "criteria",
    "destination",
    "detail",
)
UNMAPPED_COLUMNS = (
    "uid",
    "ado_id",
    "type",
    "status",
    "state",
    "iteration",
    "area",
    "triage_owner",
    "owner_source",
    "title",
)


class ExecutionError(ValueError):
    """The view cannot be built from these inputs; nothing is written."""


# --- policy -----------------------------------------------------------------------------


@dataclass(frozen=True)
class OwnerRule:
    area: str
    owner: str


@dataclass(frozen=True)
class Policy:
    """Where execution facts live in ADO, and who triages unmapped items.

    Field names are chosen in phase 0 against the ADO Server process; only the found-in
    build has an ADO default. ``expected`` holds one criterion reference
    (``<SRS number> AC-<n>`` or ``<SRS number>#AC-<n>``), ``criteria`` any number of them
    separated by ``;``, commas or new lines (the criteria a Task implements or verifies;
    ADO snapshots keep no link comments, so the criterion is not read from the link), and
    ``fixes`` one entry per release, ``;``-separated.
    """

    product_field: str | None = None
    build_field: str | None = DEFAULT_BUILD_FIELD
    expected_field: str | None = None
    criteria_field: str | None = None
    fixes_field: str | None = None
    owner_field: str | None = None
    owner_rules: tuple[OwnerRule, ...] = ()
    default_owner: str | None = None


_FIELD_KEYS = {
    "product": "product_field",
    "build": "build_field",
    "expected": "expected_field",
    "criteria": "criteria_field",
    "fixes": "fixes_field",
}


def parse_policy(text: str, where: str = "execution.yaml") -> Policy:
    """Read the execution policy; unknown keys and malformed values are errors."""
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ExecutionError(f"{where}: not YAML: {exc}") from exc
    if doc is None:
        return Policy()
    if not isinstance(doc, dict):
        raise ExecutionError(f"{where}: the policy is not a mapping")
    unknown = sorted(set(doc) - {"fields", "triage"})
    if unknown:
        raise ExecutionError(f"{where}: unknown key(s) {', '.join(map(str, unknown))}")

    def name(value: Any, label: str) -> str | None:
        if value is None:
            return None
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise ExecutionError(f"{where}: `{label}` must be a field reference name or null")
        return value

    values: dict[str, Any] = {}
    fields = doc.get("fields", {})
    if fields is None:
        fields = {}
    if not isinstance(fields, dict):
        raise ExecutionError(f"{where}: `fields` must be a mapping")
    bad = sorted(set(fields) - set(_FIELD_KEYS))
    if bad:
        raise ExecutionError(
            f"{where}: unknown field key(s) {', '.join(map(str, bad))}; "
            f"expected {', '.join(_FIELD_KEYS)}"
        )
    for key, attr in _FIELD_KEYS.items():
        if key in fields:
            values[attr] = name(fields[key], f"fields.{key}")

    triage = doc.get("triage", {})
    if triage is None:
        triage = {}
    if not isinstance(triage, dict):
        raise ExecutionError(f"{where}: `triage` must be a mapping")
    bad = sorted(set(triage) - {"field", "owners", "default"})
    if bad:
        raise ExecutionError(f"{where}: unknown triage key(s) {', '.join(map(str, bad))}")
    values["owner_field"] = name(triage.get("field"), "triage.field")
    default = triage.get("default")
    if default is not None and (not isinstance(default, str) or not default.strip()):
        raise ExecutionError(f"{where}: `triage.default` must be a non-empty owner or null")
    values["default_owner"] = default.strip() if isinstance(default, str) else None
    owners = triage.get("owners", [])
    if owners is None:
        owners = []
    if not isinstance(owners, list):
        raise ExecutionError(f"{where}: `triage.owners` must be a list")
    rules: list[OwnerRule] = []
    seen: set[str] = set()
    for i, entry in enumerate(owners):
        label = f"triage.owners[{i}]"
        if not isinstance(entry, dict) or set(entry) != {"area", "owner"}:
            raise ExecutionError(f"{where}: `{label}` must have exactly `area` and `owner`")
        area, owner = entry["area"], entry["owner"]
        if not isinstance(area, str) or not _norm_area(area):
            raise ExecutionError(f"{where}: `{label}.area` must be a non-empty area path")
        if not isinstance(owner, str) or not owner.strip():
            raise ExecutionError(f"{where}: `{label}.owner` must be a non-empty owner")
        key = _norm_area(area).casefold()
        if key in seen:
            raise ExecutionError(f"{where}: area {area!r} has two owner rules")
        seen.add(key)
        rules.append(OwnerRule(_norm_area(area), owner.strip()))
    values["owner_rules"] = tuple(rules)
    return Policy(**values)


def load_policy(path: Path | None) -> Policy:
    if path is None:
        return Policy()
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise ExecutionError(f"{path}: cannot read policy: {exc}") from exc
    return parse_policy(text, str(path))


def _norm_area(area: str) -> str:
    return area.strip().strip("\\").strip()


def triage_owner(policy: Policy, fields: dict[str, Any]) -> tuple[str, str]:
    """The owner of an item and where it came from: field, area, default or none.

    Area rules match whole path segments, case-insensitively as ADO does; the longest
    matching rule wins, so ``Platform\\IPC`` covers ``Platform\\IPC\\Ports`` but not
    ``Platform\\IPCX``.
    """
    if policy.owner_field:
        value = _text(fields.get(policy.owner_field))
        if value:
            return value, "field"
    area = _norm_area(_text(fields.get("System.AreaPath"))).casefold()
    best: OwnerRule | None = None
    for rule in policy.owner_rules:
        prefix = rule.area.casefold()
        if area == prefix or area.startswith(prefix + "\\"):
            if best is None or len(rule.area) > len(best.area):
                best = rule
    if best is not None:
        return best.owner, "area"
    if policy.default_owner:
        return policy.default_owner, "default"
    return "", "none"


# --- view -------------------------------------------------------------------------------


def _text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, dict):  # an ADO identity object
        for key in ("displayName", "uniqueName"):
            if isinstance(value.get(key), str) and value[key].strip():
                return value[key].strip()
        return ""
    return str(value).strip()


def _cell(text: str) -> str:
    """One TSV cell: tabs and every line boundary ``str.splitlines`` knows (LF, CRLF, bare
    CR, VT, FF, NEL, U+2028...) become spaces, so a row never splits."""
    return " ".join(text.replace("\t", " ").splitlines()).strip()


@dataclass(frozen=True)
class ExecLink:
    """One reconciled edge seen from one execution item."""

    item: int
    other: int
    kind: str
    direction: str  # out (item is the canonical "from"), in, or both (related)
    destination: str  # execution, or unresolved
    detail: str


@dataclass
class ExecItem:
    ado_id: int
    uid: str
    ado_type: str
    fields: dict[str, Any]
    rev: int | None
    links: list[ExecLink] = field(default_factory=list)
    status: str = "unmapped"  # mapped, unmapped, unresolved
    planning_parent: str = ""
    srs: tuple[str, ...] = ()
    owner: str = ""
    owner_source: str = ""
    product: str = ""
    build: str = ""
    expected: str = ""
    fixes: str = ""
    criteria: dict[str, tuple[str, ...]] = field(default_factory=dict)  # SRS uid -> AC IDs
    notes: list[str] = field(default_factory=list)
    tier: str = ""  # open, restricted, or empty (no gate policy, or the title is not clear)

    def criteria_of(self, srs_uid: str) -> str:
        return ",".join(self.criteria.get(srs_uid, ()))


@dataclass(frozen=True)
class SpecItem:
    """One Feature, User Story or Requirement with a full record in the captures."""

    ado_id: int
    uid: str
    number: str
    ado_type: str
    parent_uid: str
    feature_uid: str
    area: str
    tier: str  # the export tier; empty without a gate policy


@dataclass
class ExecutionView:
    collection: str
    items: dict[int, ExecItem]
    uid_of: dict[int, str]
    number_of: dict[int, str]
    resolution: Resolution
    spec_items: list[SpecItem] = field(default_factory=list)

    @property
    def ownerless(self) -> list[ExecItem]:
        """Items that need triage but have no owner: the view's findings."""
        return [i for i in self.sorted_items() if i.status != "mapped" and i.owner_source == "none"]

    def sorted_items(self) -> list[ExecItem]:
        return sorted(self.items.values(), key=lambda i: i.uid)


def build_view(
    resolution: Resolution,
    registry: Registry,
    policy: Policy,
    gate_policy: GatePolicy | None = None,
) -> ExecutionView:
    """The execution view of a resolved capture set, keyed by uid; tiers only with
    ``gate_policy``."""
    uid_of: dict[int, str] = {}
    number_of: dict[int, str] = {}
    missing: list[int] = []
    for ado_id in resolution.items:
        binding = registry.bindings.get((resolution.collection, ado_id))
        if binding is None:
            missing.append(ado_id)
            continue
        uid_of[ado_id] = binding.uid
        number_of[ado_id] = binding.number
    if missing:
        listed = ", ".join(f"#{i}" for i in sorted(missing)[:10])
        raise ExecutionError(
            f"{len(missing)} reached item(s) are not in the identity registry ({listed}); "
            "run `backlog-sync resolve` on this capture set first"
        )
    by_number = {b.number: b.uid for b in registry.bindings.values() if b.number}

    items: dict[int, ExecItem] = {}
    for ado_id, cls in resolution.items.items():
        if cls.disposition != "execution":
            continue
        record = resolution.records.get(ado_id)
        items[ado_id] = ExecItem(
            ado_id=ado_id,
            uid=uid_of[ado_id],
            ado_type=cls.ado_type,
            fields=dict(record.fields) if record else {},
            rev=cls.rev,
        )
        if record is None:
            items[ado_id].notes.append("neighbour only: no full record in the capture set")

    for edge in resolution.edges:
        if edge.destination not in ("execution", "unresolved"):
            continue
        ends = [(edge.source, edge.target, "out"), (edge.target, edge.source, "in")]
        for here, there, direction in ends:
            if here not in items:
                continue
            if edge.kind == "related":
                direction = "both"
            items[here].links.append(
                ExecLink(
                    item=here,
                    other=there,
                    kind=edge.kind,
                    direction=direction,
                    destination=edge.destination,
                    detail=edge.detail,
                )
            )

    def is_srs(ado_id: int) -> bool:
        return resolution.items[ado_id].ado_type == SRS_TYPE

    for item in items.values():
        item.links.sort(key=lambda link: (uid_of[link.other], link.kind, link.direction))
        parents = [ln for ln in item.links if ln.kind == "parent" and ln.direction == "out"]
        good_parents = [ln for ln in parents if ln.destination == "execution"]
        if len(good_parents) == 1:
            item.planning_parent = uid_of[good_parents[0].other]
        elif parents:
            item.notes.append("planning parent unresolved")
        srs_links = [ln for ln in item.links if is_srs(ln.other)]
        good = sorted({uid_of[ln.other] for ln in srs_links if ln.destination == "execution"})
        item.srs = tuple(good)
        if good:
            item.status = "mapped"
        elif srs_links:
            item.status = "unresolved"
        else:
            item.status = "unmapped"
        if item.status != "mapped":
            item.owner, item.owner_source = triage_owner(policy, item.fields)
        _execution_facts(item, policy, by_number)
    spec_tier: dict[int, str] = {}
    if gate_policy is not None:
        for ado_id, record in resolution.records.items():
            if record.ado_type in SPEC_ITEM_TYPES:
                spec_tier[ado_id] = disclosure_tier(record, gate_policy, [])
        for item in items.values():
            item.tier = _execution_tier(item, resolution, gate_policy, spec_tier)
    spec = _spec_items(resolution, uid_of, number_of, spec_tier)
    return ExecutionView(resolution.collection, items, uid_of, number_of, resolution, spec)


def _execution_tier(
    item: ExecItem, resolution: Resolution, gate_policy: GatePolicy, spec_tier: dict[int, str]
) -> str:
    """The stricter of the item's own tier and its linked SRS' tiers, by the gate's rules;
    empty when a gate rule matches the title, which no export ever clears."""
    record = resolution.records.get(item.ado_id)
    if record is None:
        item.notes.append("tier restricted: no full record")
        return "restricted"
    tiers = [disclosure_tier(record, gate_policy, item.notes)]
    for link in item.links:
        if resolution.items[link.other].ado_type != SRS_TYPE:
            continue
        note = f"tier restricted: linked SRS #{link.other} is not captured"
        if link.other not in spec_tier and note not in item.notes:
            item.notes.append(note)
        tiers.append(spec_tier.get(link.other, "restricted"))
    hits = title_hits(_text(item.fields.get("System.Title")), gate_policy)
    if hits:
        item.notes.append(f"tier empty: title matches {', '.join(hits)}")
        return ""
    return "restricted" if "restricted" in tiers else "open"


def _spec_items(
    resolution: Resolution,
    uid_of: dict[int, str],
    number_of: dict[int, str],
    spec_tier: dict[int, str],
) -> list[SpecItem]:
    """Every Feature, User Story and Requirement with a full record, linked or not."""
    parents: dict[int, list[int]] = {}
    for edge in resolution.edges:
        if edge.kind == "parent" and edge.destination != "unresolved":
            parents.setdefault(edge.source, []).append(edge.target)

    def parent(ado_id: int) -> int | None:
        found = sorted(set(parents.get(ado_id, ())))
        return found[0] if len(found) == 1 else None

    def feature(ado_id: int) -> int | None:
        """The Feature above an item, through a User Story when there is one."""
        seen = {ado_id}
        current = parent(ado_id)
        while current is not None and current not in seen:
            kind = resolution.items[current].ado_type
            if kind == FEATURE_TYPE:
                return current
            if kind not in (STORY_TYPE, SRS_TYPE):
                return None
            seen.add(current)
            current = parent(current)
        return None

    out: list[SpecItem] = []
    for ado_id, record in resolution.records.items():
        kind = record.ado_type
        if kind not in SPEC_ITEM_TYPES:
            continue
        up = parent(ado_id)
        feat = None if kind == FEATURE_TYPE else feature(ado_id)
        out.append(
            SpecItem(
                ado_id=ado_id,
                uid=uid_of[ado_id],
                number=number_of.get(ado_id, ""),
                ado_type=kind,
                parent_uid="" if up is None else uid_of.get(up, ""),
                feature_uid="" if feat is None else uid_of.get(feat, ""),
                area=_text(record.fields.get("System.AreaPath")),
                tier=spec_tier.get(ado_id, ""),
            )
        )
    return sorted(out, key=lambda s: s.uid)


def _execution_facts(item: ExecItem, policy: Policy, by_number: dict[str, str]) -> None:
    f = item.fields
    if policy.product_field:
        item.product = _text(f.get(policy.product_field))
    if policy.build_field:
        item.build = _text(f.get(policy.build_field))
    if policy.fixes_field:
        entries = re.split(r"[;\n]", _text(f.get(policy.fixes_field)))
        item.fixes = "; ".join(sorted({e.strip() for e in entries if e.strip()}))
    if policy.criteria_field:
        named: dict[str, set[str]] = {}
        for raw in re.split(r"[;,\n]", _text(f.get(policy.criteria_field))):
            ref = _criterion_ref(raw.strip(), by_number, item, "criterion")
            if ref is None:
                continue
            uid, criterion = ref
            if uid not in item.srs:
                item.notes.append(f"criterion {raw.strip()} names an SRS that is not linked")
                continue
            named.setdefault(uid, set()).add(criterion)
        item.criteria = {
            uid: tuple(sorted(ids, key=lambda c: int(c[3:]))) for uid, ids in named.items()
        }
    if policy.expected_field:
        raw = _text(f.get(policy.expected_field))
        ref = _criterion_ref(raw, by_number, item, "expected criterion")
        if ref is None:
            item.expected = raw
        else:
            item.expected = f"{ref[0]}#{ref[1]}"
            if ref[0] not in item.srs:
                item.notes.append("expected criterion's SRS is not linked")


def _criterion_ref(
    raw: str, by_number: dict[str, str], item: ExecItem, label: str
) -> tuple[str, str] | None:
    """``(SRS uid, AC-<n>)`` for ``<number> AC-<n>``; a note and None otherwise."""
    if not raw:
        return None
    match = EXPECTED_RE.match(raw)
    if not match:
        item.notes.append(f"{label} {raw!r} is not `<SRS number> AC-<n>`")
        return None
    if match.group(1) not in by_number:
        item.notes.append(f"{label} names unknown SRS {match.group(1)}")
        return None
    return by_number[match.group(1)], match.group(2)


# --- output -----------------------------------------------------------------------------


def _row(values: list[str]) -> str:
    return "\t".join(_cell(v) for v in values)


def view_text(view: ExecutionView) -> str:
    lines = ["\t".join(VIEW_COLUMNS)]
    for i in view.sorted_items():
        f = i.fields
        lines.append(
            _row(
                [
                    i.uid,
                    str(i.ado_id),
                    i.ado_type,
                    i.status,
                    _text(f.get("System.State")),
                    _text(f.get("System.Reason")),
                    _text(f.get("System.AssignedTo")),
                    _text(f.get("System.IterationPath")),
                    _text(f.get("System.AreaPath")),
                    i.planning_parent,
                    ",".join(i.srs),
                    i.owner,
                    i.product,
                    i.build,
                    i.expected,
                    i.fixes,
                    "" if i.rev is None else str(i.rev),
                    "; ".join(i.notes),
                    i.tier,
                ]
            )
        )
    return "\n".join(lines) + "\n"


def by_srs_text(view: ExecutionView) -> str:
    """Execution items under each linked SRS: a Task linked to two SRS is under both."""
    rows: list[tuple[tuple[str, ...], str]] = []
    for i in view.items.values():
        for ln in i.links:
            if view.resolution.items[ln.other].ado_type != SRS_TYPE:
                continue
            number = view.number_of[ln.other]
            values = [
                view.uid_of[ln.other],
                number,
                i.uid,
                i.ado_type,
                _text(i.fields.get("System.State")),
                ln.kind,
                ln.direction,
                i.criteria_of(view.uid_of[ln.other]),
                ln.destination,
                ln.detail,
            ]
            rows.append(((number, view.uid_of[ln.other], i.uid, ln.kind), _row(values)))
    return "\n".join(["\t".join(BY_SRS_COLUMNS)] + [r for _, r in sorted(rows)]) + "\n"


def links_text(view: ExecutionView) -> str:
    rows = []
    for i in view.sorted_items():
        for ln in i.links:
            other = view.resolution.items[ln.other]
            rows.append(
                _row(
                    [
                        i.uid,
                        ln.kind,
                        ln.direction,
                        view.uid_of[ln.other],
                        view.number_of[ln.other],
                        other.ado_type,
                        other.disposition,
                        i.criteria_of(view.uid_of[ln.other]),
                        ln.destination,
                        ln.detail,
                    ]
                )
            )
    return "\n".join(["\t".join(LINK_COLUMNS)] + rows) + "\n"


def spec_items_text(view: ExecutionView) -> str:
    """One row per Feature, User Story and Requirement in the captures. No title."""
    rows = [
        _row(
            [
                s.uid,
                str(s.ado_id),
                s.number,
                s.ado_type,
                s.parent_uid,
                s.feature_uid,
                s.area,
                s.tier,
            ]
        )
        for s in view.spec_items
    ]
    return "\n".join(["\t".join(SPEC_ITEM_COLUMNS)] + rows) + "\n"


def unmapped_text(view: ExecutionView) -> str:
    """Triage report: every execution item with no agreed SRS link, and its owner."""
    rows = []
    for i in view.sorted_items():
        if i.status == "mapped":
            continue
        f = i.fields
        rows.append(
            _row(
                [
                    i.uid,
                    str(i.ado_id),
                    i.ado_type,
                    i.status,
                    _text(f.get("System.State")),
                    _text(f.get("System.IterationPath")),
                    _text(f.get("System.AreaPath")),
                    i.owner,
                    i.owner_source,
                    _text(f.get("System.Title")),
                ]
            )
        )
    return "\n".join(["\t".join(UNMAPPED_COLUMNS)] + rows) + "\n"


def tree_root_above(path: Path) -> Path | None:
    """The nearest directory at or above ``path`` that looks like an item tree root."""
    for candidate in [path, *path.parents]:
        if any((candidate / marker).exists() for marker in TREE_MARKERS):
            return candidate
    return None


def write_view(
    manifest: Manifest,
    registry: Registry,
    registry_version: int,
    policy: Policy,
    out: Path,
    gate_policy: GatePolicy | None = None,
) -> ExecutionView:
    """Build the view and expose it in ``out``, which must be missing or empty.

    Files are staged in a private sibling directory and moved into place together;
    ``manifest.json``, tied to the registry version read, is written last. ``out`` must
    not be inside an item tree, judged on its physical path with symlinks resolved, so the
    view can never land in a published projection.
    """
    # The physical location: symlinks anywhere in the path, dangling ones included, are
    # followed, so an alias outside a tree cannot hide that the target is inside one. The
    # checked path is the one staged into and replaced.
    out = out.resolve()
    if out.exists() and (not out.is_dir() or any(out.iterdir())):
        raise ExecutionError(f"{out} exists and is not an empty directory")
    tree = tree_root_above(out.parent if not out.exists() else out)
    if tree is not None:
        raise ExecutionError(
            f"{out} is inside the item tree {tree}; the execution view is private and "
            "goes next to the identity registry, never into a tree"
        )
    resolution = resolve_captures(manifest)
    view = build_view(resolution, registry, policy, gate_policy)
    out.parent.mkdir(parents=True, exist_ok=True)
    staging = Path(tempfile.mkdtemp(prefix=f".{out.name}.staging-", dir=out.parent))
    try:
        texts = {
            "view.tsv": view_text(view),
            "by_srs.tsv": by_srs_text(view),
            "links.tsv": links_text(view),
            "unmapped.tsv": unmapped_text(view),
            "spec_items.tsv": spec_items_text(view),
        }
        for name, text in texts.items():
            (staging / name).write_text(text, encoding="utf-8")
        if out.exists():
            out.rmdir()
        os.replace(staging, out)
    finally:
        if staging.exists():
            shutil.rmtree(staging)
    counts: dict[str, int] = {}
    for item in view.items.values():
        counts[item.status] = counts.get(item.status, 0) + 1
    exposed = {
        "registry_version": registry_version,
        "collection": manifest.collection,
        "project": manifest.project,
        "captures": [
            {"id": e.id, "role": e.role, "query_id": e.query_id, "sha256": e.sha256}
            for e in sorted(manifest.captures, key=lambda e: (e.captured_at, e.id))
        ],
        "counts": dict(sorted(counts.items())),
        "ownerless": [i.uid for i in view.ownerless],
    }
    (out / "manifest.json").write_text(
        json.dumps(exposed, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    return view
