"""ADO work item history for cycle time: which IDs, what to fetch, landing and reading back.

``land`` fetches the update history of a set of work items with
``ado_common.updates.fetch_history`` (CT-001) and lands one payload per work item in
the landing store (source ``ado``, kind ``work_item_history``). The IDs come from an
ID file, from ADO saved queries and from the ``ado_id`` column of backlog-sync's
``spec_items.tsv``; each is fetched once.

The payload is what CT-001 returns for that item: its changes to the requested fields
and its added and removed links, in revision order. CT-001 refuses identity fields
and identity values and never reads who made a revision, so no identity value can
reach the store. A link to anything but a work item keeps its URL only when it is an
ADO artifact link (``vstfs:``, a commit or a build); a hyperlink is free text and can
name a person (``mailto:``, a personal share), so its URL is dropped, as is an
attachment's file name and every link comment. Free text that is not an identity is
landed when its field is requested: the title (Tasks need it for their activity, CT-012) and the tags. Long
text fields (description, discussion) are not requested by default.

A requested field whose value is shaped like an identity (even a title such as
``Ask Bob <bob@example.test>``) stops the whole fetch before anything lands: CT-001
fails closed, and so does landing.

Because only requested fields are landed, a field added to ``AdoFields`` later needs
a new fetch. Landing the same history again adds no payload row, only an observation.

Work items the server reports as missing or unreadable are listed in the run's
``params`` under ``missing``; nothing records that an item vanished (open question,
see docs/specs/cycle-time.md#from-the-landing-store).
"""

from __future__ import annotations

import csv
import datetime as dt
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ...ado_common import updates as ado_updates
from ...ado_common.query import query_result_ids
from ...ado_common.updates import (
    FIELD_STATE,
    FieldChange,
    History,
    LinkChange,
    UpdatesClient,
    check_fields,
    fetch_history,
)
from ..store import LandingStore

SOURCE = "ado"
KIND = "work_item_history"
PAYLOAD_SCHEMA = "workflow-automations/cycle-time-ado-history"
PAYLOAD_VERSION = 1

FIELD_TYPE = "System.WorkItemType"
FIELD_TITLE = "System.Title"
FIELD_CREATED = "System.CreatedDate"
FIELD_ITERATION = "System.IterationPath"
FIELD_TAGS = "System.Tags"
DEFAULT_TEAM_FIELD = "System.AreaPath"
# The steering rank (value-stream spec); 1 is the top.
DEFAULT_RANK_FIELD = "Microsoft.VSTS.Common.BusinessValue"
SPEC_ITEM_ID_COLUMN = "ado_id"
SPEC_ITEM_UID_COLUMN = "uid"


class AdoIngestError(ValueError):
    """An ID source, field configuration or landed payload that can't be used."""


@dataclass(frozen=True)
class AdoFields:
    """Which ADO fields carry what cycle time reads.

    ``origin_date`` and ``origin_kind`` are the BRQ's origin fields (value-stream spec,
    L0); they are custom per collection, so there is no default. ``extra`` adds fields
    to land without reading them yet.
    """

    team: str = DEFAULT_TEAM_FIELD
    rank: str = DEFAULT_RANK_FIELD
    origin_date: str | None = None
    origin_kind: str | None = None
    extra: tuple[str, ...] = ()

    def requested(self) -> tuple[str, ...]:
        """Every field to fetch, each once; identity fields are refused (CT-001)."""
        names = [
            FIELD_STATE,
            FIELD_TYPE,
            FIELD_TITLE,
            FIELD_CREATED,
            FIELD_ITERATION,
            FIELD_TAGS,
            self.team,
            self.rank,
        ]
        names += [n for n in (self.origin_date, self.origin_kind) if n]
        names += list(self.extra)
        return check_fields(names)


@dataclass
class LandResult:
    """What one ``land`` call did: work items landed, how many payloads were new."""

    landed: list[int] = field(default_factory=list)
    new: int = 0
    missing: list[int] = field(default_factory=list)


# ---------------------------------------------------------------------- ID sources


def read_id_file(path: Path) -> list[int]:
    """Work item IDs, one per line, optionally as ``#123``; blank lines and ``# ...``
    comments are skipped. Anything else is refused with its line number."""
    ids: list[int] = []
    for number, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("# ") or line == "#":
            continue
        text = line[1:] if line.startswith("#") else line
        if not text.isdecimal() or int(text) < 1:
            raise AdoIngestError(f"{path}:{number}: {line!r} is not a work item ID")
        ids.append(int(text))
    return list(dict.fromkeys(ids))


def read_spec_items(path: Path) -> dict[int, str]:
    """ADO ID → uid from backlog-sync's ``spec_items.tsv`` (BS-022); other columns
    are not read. A row without an ADO ID (an SRS not yet in ADO) is skipped."""
    with path.open(encoding="utf-8-sig", newline="") as handle:
        reader = csv.DictReader(handle, delimiter="\t", quoting=csv.QUOTE_NONE)
        columns = reader.fieldnames or []
        if SPEC_ITEM_ID_COLUMN not in columns or SPEC_ITEM_UID_COLUMN not in columns:
            raise AdoIngestError(
                f"{path}: needs the columns {SPEC_ITEM_UID_COLUMN} and {SPEC_ITEM_ID_COLUMN}"
            )
        uids: dict[int, str] = {}
        for number, row in enumerate(reader, start=2):
            text = (row.get(SPEC_ITEM_ID_COLUMN) or "").strip()
            if not text:
                continue
            if not text.isdecimal():
                raise AdoIngestError(f"{path}:{number}: ado_id {text!r} is not a work item ID")
            uids[int(text)] = (row.get(SPEC_ITEM_UID_COLUMN) or "").strip()
    return uids


def query_ids(client: Any, query_id: str) -> list[int]:
    """The work items of an ADO saved query (flat, tree or one-hop), each once."""
    return query_result_ids(client.query_by_id(id=query_id))


# ------------------------------------------------------------------------ landing


def land(
    store: LandingStore,
    client: UpdatesClient,
    *,
    ids: Iterable[int] = (),
    queries: Iterable[str] = (),
    spec_items: Mapping[int, str] | None = None,
    fields: AdoFields | None = None,
    project: str | None = None,
) -> LandResult:
    """Fetch the history of every listed work item, then land it in one run.

    ``client`` needs ``get_updates`` (and ``query_by_id`` when ``queries`` are given).
    Everything is fetched before the run opens, so a failed fetch lands nothing.
    """
    fields = fields or AdoFields()
    names = fields.requested()
    query_list = list(queries)
    wanted: dict[int, None] = {}
    for wi_id in ids:
        wanted[_id(wi_id)] = None
    for query in query_list:
        for wi_id in query_ids(client, query):
            wanted[_id(wi_id)] = None
    for wi_id in spec_items or {}:
        wanted[_id(wi_id)] = None
    history = fetch_history(client, wanted, fields=names, links=True, project=project)
    payloads = payloads_from_history(history, list(wanted), names)
    params = {
        "project": project,
        "ids": sorted(wanted),
        "queries": query_list,
        "spec_items": spec_items is not None,
        "fields": list(names),
        "missing": sorted(history.missing),
    }
    result = LandResult(missing=sorted(history.missing))
    with store.run(SOURCE, params=params) as run:
        for wi_id, payload in payloads.items():
            if run.put_json(KIND, wi_id, payload, fetched_at=run.started_at):
                result.new += 1
            result.landed.append(wi_id)
    return result


def payloads_from_history(
    history: History, ids: Iterable[int], fields: Iterable[str]
) -> dict[int, dict[str, Any]]:
    """One payload per work item that is not missing, in ``ids`` order."""
    missing = set(history.missing)
    by_item: dict[int, dict[str, Any]] = {}
    names = list(fields)
    for wi_id in ids:
        if wi_id not in missing:
            by_item[wi_id] = {
                "schema": PAYLOAD_SCHEMA,
                "version": PAYLOAD_VERSION,
                "id": wi_id,
                "fields_requested": names,
                "fields": [],
                "links": [],
            }
    for change in history.fields:
        if change.work_item_id in by_item:
            by_item[change.work_item_id]["fields"].append(
                {
                    "rev": change.rev,
                    "changed_date": _jsonable(change.changed_date),
                    "field": change.field,
                    "old": _jsonable(change.old_value),
                    "new": _jsonable(change.new_value),
                }
            )
    for link in history.links:
        if link.work_item_id in by_item:
            by_item[link.work_item_id]["links"].append(
                {
                    "rev": link.rev,
                    "changed_date": _jsonable(link.changed_date),
                    "action": link.action,
                    "rel": link.rel,
                    "url": _link_url(link),
                    "target_id": link.target_id,
                    "name": link.name if _link_url(link) is not None else None,
                }
            )
    return by_item


# ------------------------------------------------------------------------ reading


@dataclass(frozen=True)
class LandedItem:
    """One work item's landed history, as CT-001 records."""

    id: int
    fields_requested: tuple[str, ...]
    fields: tuple[FieldChange, ...]
    links: tuple[LinkChange, ...]

    def values(self, name: str) -> list[FieldChange]:
        """Changes to one field (case-insensitive name), in revision order."""
        key = name.casefold()
        return [c for c in self.fields if c.field.casefold() == key]

    def current(self, name: str) -> Any:
        """The field's value after the last landed change, or None."""
        changes = self.values(name)
        return changes[-1].new_value if changes else None

    def requested(self, name: str) -> bool:
        return name.casefold() in {n.casefold() for n in self.fields_requested}


def read_items(store: LandingStore, as_of: dt.datetime | str | None = None) -> list[LandedItem]:
    """Each work item's last landed history at or before ``as_of``, by ID."""
    items = [parse_payload(r.json(), r.object_id) for r in store.latest(SOURCE, KIND, as_of)]
    return sorted(items, key=lambda i: i.id)


def parse_payload(data: Any, where: str = "payload") -> LandedItem:
    if not isinstance(data, dict) or data.get("schema") != PAYLOAD_SCHEMA:
        raise AdoIngestError(f"work item {where}: not a {PAYLOAD_SCHEMA} payload")
    if data.get("version") != PAYLOAD_VERSION:
        raise AdoIngestError(f"work item {where}: payload version must be {PAYLOAD_VERSION}")
    wi_id = _id(data.get("id"))
    try:
        fields = tuple(
            FieldChange(wi_id, int(c["rev"]), c["changed_date"], c["field"], c["old"], c["new"])
            for c in data.get("fields") or []
        )
        links = tuple(
            LinkChange(
                wi_id,
                int(c["rev"]),
                c["changed_date"],
                c["action"],
                c["rel"],
                c["url"],
                c["target_id"],
                c["name"],
            )
            for c in data.get("links") or []
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise AdoIngestError(f"work item {wi_id}: malformed landed change ({exc})") from exc
    requested = tuple(str(n) for n in data.get("fields_requested") or [])
    return LandedItem(wi_id, requested, fields, links)


def _id(value: Any) -> int:
    if isinstance(value, bool) or not isinstance(value, int | str):
        raise AdoIngestError(f"{value!r} is not a work item ID")
    text = str(value).strip()
    if not text.isdecimal() or int(text) < 1:
        raise AdoIngestError(f"{value!r} is not a work item ID")
    return int(text)


def _link_url(link: LinkChange) -> str | None:
    """A work item or ``vstfs:`` artifact link's URL; None for a hyperlink or an attached
    file (free text, which can name a person). The link's name follows the same rule."""
    url = link.url or ""
    if link.target_id is not None or url.lower().startswith("vstfs:"):
        return link.url
    return None


def _jsonable(value: Any, nested: bool = False) -> Any:
    """A field value as JSON data: SDK dates become ISO text, other objects are refused.

    CT-001 checks only a value's top level for an identity; a nested one is refused here.
    """
    if nested and isinstance(value, str | Mapping) and ado_updates._is_identity(value):
        raise ado_updates.IdentityFieldError("a field value holds a nested identity")
    if value is None or isinstance(value, str | int | float | bool):
        return value
    if isinstance(value, dt.datetime):
        return value.isoformat()
    if isinstance(value, list | tuple):
        return [_jsonable(v, True) for v in value]
    if isinstance(value, Mapping):
        return {str(k): _jsonable(v, True) for k, v in value.items()}
    raise AdoIngestError(f"field value of type {type(value).__name__} can't be landed")
