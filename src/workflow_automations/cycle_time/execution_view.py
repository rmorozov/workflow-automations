"""Read backlog-sync's execution view and attach it to cycle-time work items.

The view is the private directory ``backlog-sync execution`` writes: ``view.tsv`` for Tasks
and Bugs, ``by_srs.tsv`` for their SRS links, ``spec_items.tsv`` for every Feature, User
Story and Requirement, and ``manifest.json``, written last. cycle-time reads links from
here instead of deriving them (the value-stream coupling contract).

What is kept: per work item its uid, linked SRS uids with their criteria, planning parent
and tier; per spec item its uid, ADO ID, type, parent, BRQ (the Feature above it) and tier.
What is never kept: the ``assignee`` column, dropped while reading, and the spec number,
which the tier alone does not clear. Error messages name files, lines and columns, never a
cell's value, so no assignee, title or number reaches them.
"""

from __future__ import annotations

import dataclasses
import json
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from workflow_automations.cycle_time.model import TIERS, Input

VIEW_COLUMNS = frozenset(
    (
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
)
BY_SRS_COLUMNS = frozenset(
    (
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
)
SPEC_ITEM_COLUMNS = frozenset(
    ("uid", "ado_id", "number", "type", "parent_uid", "feature_uid", "area", "tier")
)
DROPPED = frozenset(("assignee",))
SRS_TYPE = "Requirement"
DESTINATIONS = ("execution", "unresolved")


class ViewError(ValueError):
    """The directory is not a readable backlog-sync execution view."""


@dataclass(frozen=True)
class ItemLink:
    """What the view says about one Task or Bug."""

    uid: str
    ado_id: int
    type: str
    planning_parent: str  # uid, or empty
    srs: tuple[str, ...]  # linked SRS uids, execution destination only
    criteria: dict[str, tuple[str, ...]] = field(default_factory=dict)  # SRS uid -> AC IDs
    tier: str = ""  # open, restricted, or empty (no tier: treated as restricted)

    @property
    def linked(self) -> bool:
        return bool(self.srs)


@dataclass(frozen=True)
class SpecItem:
    """One Feature, User Story or Requirement (SRS). Never a title or a number."""

    uid: str
    ado_id: int
    type: str
    parent_uid: str
    brq: str  # uid of the Feature above it, through a User Story when there is one
    tier: str


@dataclass
class ExecutionView:
    collection: str
    items: dict[int, ItemLink]  # by ADO ID
    spec_items: dict[str, SpecItem]  # by uid
    unresolved: int = 0  # by_srs.tsv rows with destination unresolved: counted, not attached

    @property
    def srs(self) -> dict[str, SpecItem]:
        return {u: s for u, s in self.spec_items.items() if s.type == SRS_TYPE}


def _rows(path: Path, columns: frozenset[str]) -> list[dict[str, str]]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise ViewError(f"{path.name} is missing; not an execution view") from exc
    except UnicodeDecodeError as exc:
        raise ViewError(f"{path.name}: not UTF-8") from exc
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines.pop()
    if not lines:
        raise ViewError(f"{path.name}: no header")
    header = lines[0].split("\t")
    if len(set(header)) != len(header) or set(header) != columns:
        unknown = sorted(set(header) - columns)
        missing = sorted(columns - set(header))
        parts = []
        if unknown:
            # Counted, never named: a header line that is really a data row (header
            # lost, file cut) must not echo its cells, an assignee among them.
            parts.append(f"{len(unknown)} unknown")
        if missing:
            parts.append(f"missing {', '.join(missing)}")
        if len(set(header)) != len(header):
            parts.append("repeated column")
        raise ViewError(f"{path.name}: unexpected column set ({'; '.join(parts)})")
    keep = [(i, name) for i, name in enumerate(header) if name not in DROPPED]
    rows = []
    for number, line in enumerate(lines[1:], start=2):
        cells = line.split("\t")
        if len(cells) != len(header):
            raise ViewError(
                f"{path.name} line {number}: {len(cells)} cells, header has {len(header)}"
            )
        rows.append({name: cells[i].strip() for i, name in keep})
    return rows


def _ado_id(row: dict[str, str], where: str) -> int:
    value = row["ado_id"]
    if not value.isascii() or not value.isdigit() or int(value) == 0:
        raise ViewError(f"{where}: ado_id is not a positive integer")
    return int(value)


def _tier(row: dict[str, str], where: str) -> str:
    tier = row["tier"]
    if tier and tier not in TIERS:
        raise ViewError(f"{where}: tier must be {', '.join(TIERS)} or empty")
    return tier


def _uids(value: str) -> tuple[str, ...]:
    return tuple(sorted({u.strip() for u in value.split(",") if u.strip()}))


def read(directory: Path) -> ExecutionView:
    """Read a view directory; refuse a partial one or one with another column set."""
    if not directory.is_dir():
        raise ViewError(f"{directory} is not a directory")
    manifest_path = directory / "manifest.json"
    try:
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ViewError("manifest.json is missing; the view is incomplete") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ViewError("manifest.json: not JSON") from exc
    if not isinstance(manifest, dict) or not isinstance(manifest.get("collection"), str):
        raise ViewError("manifest.json: no collection")

    spec: dict[str, SpecItem] = {}
    for n, row in enumerate(_rows(directory / "spec_items.tsv", SPEC_ITEM_COLUMNS), start=2):
        where = f"spec_items.tsv line {n}"
        if not row["uid"] or row["uid"] in spec:
            raise ViewError(f"{where}: uid empty or repeated")
        spec[row["uid"]] = SpecItem(
            uid=row["uid"],
            ado_id=_ado_id(row, where),
            type=row["type"],
            parent_uid=row["parent_uid"],
            brq=row["feature_uid"],
            tier=_tier(row, where),
        )

    criteria: dict[str, dict[str, tuple[str, ...]]] = defaultdict(dict)
    unresolved = 0
    for n, row in enumerate(_rows(directory / "by_srs.tsv", BY_SRS_COLUMNS), start=2):
        where = f"by_srs.tsv line {n}"
        if row["destination"] not in DESTINATIONS:
            raise ViewError(f"{where}: destination must be {' or '.join(DESTINATIONS)}")
        if row["destination"] == "unresolved":
            unresolved += 1
            continue
        found = _uids(row["criteria"])
        if found:
            criteria[row["item_uid"]][row["srs_uid"]] = found

    items: dict[int, ItemLink] = {}
    seen: set[str] = set()
    for n, row in enumerate(_rows(directory / "view.tsv", VIEW_COLUMNS), start=2):
        where = f"view.tsv line {n}"
        ado_id = _ado_id(row, where)
        if ado_id in items or not row["uid"] or row["uid"] in seen:
            raise ViewError(f"{where}: ADO ID or uid empty or repeated")
        seen.add(row["uid"])
        srs = _uids(row["srs"])
        mine = criteria.get(row["uid"], {})
        items[ado_id] = ItemLink(
            uid=row["uid"],
            ado_id=ado_id,
            type=row["type"],
            planning_parent=row["planning_parent"],
            srs=srs,
            criteria={s: mine[s] for s in srs if s in mine},
            tier=_tier(row, where),
        )
    return ExecutionView(manifest["collection"], items, spec, unresolved)


@dataclass
class Attached:
    """The input with the view applied, and what could not be linked."""

    data: Input
    links: dict[int, ItemLink]  # work item ID -> its view entry
    unlinked: list[int]  # missing from the view, or with no SRS; never dropped
    unresolved: int


def attach(data: Input, view: ExecutionView) -> Attached:
    """Replace each work item's tier and SRS-linked flag with the view's.

    An empty tier, or an item missing from the view, becomes ``restricted``, so a title is
    shown only when backlog-sync says ``open``. ``srs_linked`` is true exactly when the
    view links the item to an SRS; spans then give a linked Bug its nightly split.
    """
    items = {}
    links: dict[int, ItemLink] = {}
    unlinked: list[int] = []
    for wi_id, item in data.work_items.items():
        link = view.items.get(wi_id)
        if link is not None:
            links[wi_id] = link
        if link is None or not link.linked:
            unlinked.append(wi_id)
        tier = link.tier if link is not None and link.tier else "restricted"
        linked = link is not None and link.linked
        items[wi_id] = dataclasses.replace(item, tier=tier, srs_linked=linked)
    return Attached(
        dataclasses.replace(data, work_items=items), links, sorted(unlinked), view.unresolved
    )


def notes(attached: Attached) -> list[str]:
    """The unlinked share per team and the unresolved link count, as lines to print."""
    by_team: dict[str, list[int]] = defaultdict(list)
    for item in attached.data.work_items.values():
        by_team[item.team].append(item.id)
    unlinked = set(attached.unlinked)
    lines = []
    for team, ids in sorted(by_team.items()):
        count = sum(i in unlinked for i in ids)
        bugs = sum(i in unlinked and attached.data.work_items[i].type == "Bug" for i in ids)
        lines.append(
            f"{team or 'No team'}: {count} of {len(ids)} work items without an SRS "
            f"({count / len(ids):.0%}), {bugs} of them Bugs"
        )
    if attached.unresolved:
        lines.append(f"Unresolved SRS links in the execution view: {attached.unresolved}")
    return lines
