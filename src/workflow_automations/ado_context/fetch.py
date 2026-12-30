"""Read a work item and the few items around it from ADO, or from a saved snapshot.

The walk is short and fixed: the requested items, everything they link to, then the
parents of linked requirements, user stories and features. ``fetch`` only sends batch
reads; the result is an ``ado_common.snapshot``, so a saved run replays offline.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from typing import Any

from workflow_automations.ado_common.query import ADO_BATCH_LIMIT, chunks
from workflow_automations.ado_common.relations import HIERARCHY_REVERSE
from workflow_automations.ado_common.snapshot import RawSnapshot, utc_timestamp

PRODUCER = "ado-context"
# Spec type -> the directory of its files. The walk goes up through these only.
SPEC_DIRS = {
    "Requirement": "spec/requirements",
    "User Story": "spec/stories",
    "Feature": "spec/features",
}

_WORK_ITEM_URL = re.compile(r"/workitems/(\d+)/?$", re.IGNORECASE)
Item = dict[str, Any]


def is_remote(relation: dict[str, Any]) -> bool:
    """A link to a work item of another collection, whose ID means nothing in this one."""
    return ".Remote." in (relation.get("rel") or "")


def link_target(relation: dict[str, Any]) -> int | None:
    """The linked work item of this collection; None for files, hyperlinks and the rest."""
    match = _WORK_ITEM_URL.search(relation.get("url") or "")
    return None if match is None or is_remote(relation) else int(match.group(1))


def targets(item: Item) -> list[int]:
    found = (link_target(r) for r in item["relations"])
    return list(dict.fromkeys(t for t in found if t is not None and t != item["id"]))


def parents(item: Item) -> list[int]:
    found = (link_target(r) for r in item["relations"] if r["rel"] == HIERARCHY_REVERSE)
    return list(dict.fromkeys(t for t in found if t is not None and t != item["id"]))


def walk(ids: Iterable[int], read: Callable[[list[int]], list[Item]]) -> tuple[list[Item], set]:
    """The items of the fixed walk in reading order, and the IDs that were not returned."""
    items: dict[int, Item] = {}
    omitted: set[int] = set()

    def load(wanted: Iterable[int]) -> list[Item]:
        todo = [i for i in dict.fromkeys(wanted) if i not in items and i not in omitted]
        if not todo:
            return []
        got = {item["id"]: item for item in read(todo)}
        omitted.update(i for i in todo if i not in got)
        new = [got[i] for i in todo if i in got]
        items.update((item["id"], item) for item in new)
        return new

    seeds = load(ids)
    level = load(t for item in seeds for t in targets(item))
    while level:  # ends at the top, or in a cycle: load returns only items not yet read
        spec = [i for i in level if i["fields"].get("System.WorkItemType") in SPEC_DIRS]
        level = load(p for item in spec for p in parents(item))
    return list(items.values()), omitted


def fetch(client: Any, ids: list[int], base_url: str) -> RawSnapshot:
    """Run the walk with an ADO work-item tracking client."""
    from azure.devops.v7_0.work_item_tracking.models import WorkItemBatchGetRequest

    def read(wanted: list[int]) -> list[Item]:
        out: list[Item] = []
        for chunk in chunks(wanted, ADO_BATCH_LIMIT):
            request = WorkItemBatchGetRequest(ids=chunk, expand="Relations", error_policy="Omit")
            for wi in client.get_work_items_batch(request) or []:
                if wi is None:
                    continue
                relations = [{"rel": r.rel or "", "url": r.url} for r in wi.relations or []]
                # The server gives the revision beside the fields, not among them.
                fields = {"System.Rev": wi.rev, **(wi.fields or {})}
                out.append({"id": wi.id, "fields": fields, "relations": relations})
        return out

    items, omitted = walk(ids, read)
    return RawSnapshot(
        producer=PRODUCER,
        source={"base_url": base_url},
        roots=list(ids),
        items=items,
        omitted=sorted(omitted),
        captured_at=utc_timestamp(),
    )


@contextmanager
def connected(url: str, cert_dir: str | None) -> Iterator[Any]:
    """A work-item tracking client, Kerberos-authenticated for the block."""
    from workflow_automations.ado_common import session

    with session.ca_bundle(cert_dir) as bundle:
        connection = session.connect(url.rstrip("/"), ca_bundle=bundle)
        yield connection.clients.get_work_item_tracking_client()
