"""Read-only history of chosen work item fields, from the ADO updates (revisions) API.

`fetch_history()` pages through each work item's updates with the SDK's
``WorkItemTrackingClient.get_updates`` and returns every change to the requested
fields, plus added and removed links when asked, in revision order. ``System.State``
is the default field. A work item the server reports as missing or unreadable is
listed in ``History.missing``; any other error propagates.

Identity values never leave this module: identity fields cannot be requested, a
requested field whose value turns out to be an identity is refused, and the
revision's author (``revised_by``) is never read. Link attributes are dropped
except the link's ``name``, since a link comment is free text.

Standard library only: the client is passed in, so the SDK is needed only by the
caller that connects (see `ado_common.session`).
"""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Protocol

from .query import ADO_BATCH_LIMIT
from .workitem import relation_target_id

FIELD_STATE = "System.State"
FIELD_CHANGED_DATE = "System.ChangedDate"
FIELD_AUTHORIZED_DATE = "System.AuthorizedDate"
DEFAULT_FIELDS: tuple[str, ...] = (FIELD_STATE,)

# Fields whose values name people. Refused by name; other identity-typed fields
# (custom ones included) are refused when a value turns out to be an identity.
IDENTITY_FIELDS = frozenset(
    {
        "System.AssignedTo",
        "System.AuthorizedAs",
        "System.ChangedBy",
        "System.CreatedBy",
        "System.RevisedBy",
        "Microsoft.VSTS.Common.ActivatedBy",
        "Microsoft.VSTS.Common.ClosedBy",
        "Microsoft.VSTS.Common.ResolvedBy",
        "Microsoft.VSTS.Common.ReviewedBy",
        "Microsoft.VSTS.CodeReview.AcceptedBy",
    }
)
# Keys of an identity reference, as JSON (camelCase) or SDK model (snake_case).
_IDENTITY_KEYS = frozenset(
    {"uniqueName", "unique_name", "descriptor", "displayName", "display_name"}
)

# An identity as text, which old API versions return: "Name <DOMAIN\\user>" or "Name <a@b>".
# The whole value must have that shape, so an autolink inside free text is not refused.
_IDENTITY_TEXT = re.compile(r"[^<>]*<[^<>\s]+[\\@][^<>\s]+>\s*")
_IDENTITY_NAMES = frozenset(n.casefold() for n in IDENTITY_FIELDS)

# Server messages for a work item that does not exist or cannot be read.
_MISSING_CODES = ("TF401232", "VS402323")
_MISSING_TYPE_KEYS = frozenset({"WorkItemUnauthorizedAccessException", "WorkItemNotFoundException"})


class IdentityFieldError(ValueError):
    """A request or a server response would expose an identity value."""


class UpdatesClient(Protocol):
    """The part of the SDK's WorkItemTrackingClient this module calls."""

    def get_updates(
        self, id: int, project: str | None = None, top: int | None = None, skip: int | None = None
    ) -> Sequence[Any]: ...


@dataclass(frozen=True)
class FieldChange:
    """One revision's change to one field, named as the server spells it.

    ``changed_date`` is ADO's ISO text from ``System.ChangedDate`` (else
    ``System.AuthorizedDate``), or None when the revision carries neither.
    """

    work_item_id: int
    rev: int
    changed_date: str | None
    field: str
    old_value: Any
    new_value: Any


@dataclass(frozen=True)
class LinkChange:
    """A link added or removed in one revision.

    ``target_id`` is the linked work item, or None for a hyperlink or artifact
    link (a commit, a build), whose ``url`` then says what it points to.
    """

    work_item_id: int
    rev: int
    changed_date: str | None
    action: str  # "added" or "removed"
    rel: str | None
    url: str | None
    target_id: int | None
    name: str | None


@dataclass
class History:
    """Changes in work item order (as requested, each ID once), then revision order."""

    fields: list[FieldChange] = field(default_factory=list)
    links: list[LinkChange] = field(default_factory=list)
    missing: list[int] = field(default_factory=list)


def check_fields(fields: Iterable[str]) -> tuple[str, ...]:
    """The requested fields, each once in order; refuses none, blanks and identity fields.

    Reference names are case-insensitive in ADO, so names that differ only in
    case count as one, and the first spelling is kept.
    """
    if isinstance(fields, str):
        raise ValueError("fields must be a list of reference names, not one string")
    names: dict[str, str] = {}
    for name in fields:
        if not isinstance(name, str) or not name.strip():
            raise ValueError(f"invalid field reference name: {name!r}")
        names.setdefault(name.strip().casefold(), name.strip())
    if not names:
        raise ValueError("at least one field is required")
    refused = sorted(n for k, n in names.items() if k in _IDENTITY_NAMES)
    if refused:
        raise IdentityFieldError(f"identity fields cannot be fetched: {', '.join(refused)}")
    return tuple(names.values())


def is_missing_error(exc: BaseException) -> bool:
    """True when *exc* is the server saying a work item is missing or unreadable."""
    if getattr(exc, "type_key", None) in _MISSING_TYPE_KEYS:
        return True
    text = f"{getattr(exc, 'message', '') or ''} {exc}"
    return any(code in text for code in _MISSING_CODES)


def fetch_history(
    client: UpdatesClient,
    ids: Iterable[int],
    *,
    fields: Iterable[str] = DEFAULT_FIELDS,
    links: bool = False,
    project: str | None = None,
    page_size: int = ADO_BATCH_LIMIT,
) -> History:
    """Changes to *fields* (and links, if *links*) of each work item in *ids*.

    Each item's updates are read in pages of *page_size* (at most the ADO limit
    of 200) until a short page, or a page with no new revision. Duplicate IDs are
    fetched once. ADO has no multi-item updates endpoint, so this makes at least
    one request per work item. An identity value in a requested field raises
    `IdentityFieldError` naming the work item and field; nothing is returned.
    """
    names = check_fields(fields)
    if not 1 <= page_size <= ADO_BATCH_LIMIT:
        raise ValueError(f"page size must be 1..{ADO_BATCH_LIMIT}, got {page_size}")
    history = History()
    for wi_id in dict.fromkeys(int(i) for i in ids):
        try:
            updates = _all_updates(client, wi_id, project, page_size)
        except Exception as exc:
            if not is_missing_error(exc):
                raise
            history.missing.append(wi_id)
            continue
        for update in sorted(updates, key=lambda u: int(u.rev)):
            _collect(history, wi_id, update, names, links)
    return history


def _all_updates(client: UpdatesClient, wi_id: int, project: str | None, top: int) -> list[Any]:
    out: list[Any] = []
    seen: set[Any] = set()
    skip = 0
    while True:
        page = list(client.get_updates(wi_id, project=project, top=top, skip=skip) or [])
        skip += len(page)
        new = [u for u in page if _update_key(u) not in seen]
        seen.update(_update_key(u) for u in new)
        out.extend(new)
        # A server that ignores $skip would repeat a page forever.
        if len(page) < top or not new:
            return out


def _update_key(update: Any) -> Any:
    """The update's own id, else its revision: what tells two pages' items apart."""
    update_id = getattr(update, "id", None)
    return ("id", update_id) if update_id is not None else ("rev", int(update.rev))


def _collect(
    history: History, wi_id: int, update: Any, names: tuple[str, ...], links: bool
) -> None:
    rev = int(update.rev)
    server = _field_updates(update)
    changed = {k.casefold(): v for k, v in server.items()}
    spelled = {k.casefold(): k for k in server}
    date = _new_value(changed.get(FIELD_CHANGED_DATE.casefold())) or _new_value(
        changed.get(FIELD_AUTHORIZED_DATE.casefold())
    )
    for name in names:
        key = name.casefold()
        if key not in changed:
            continue
        old, new = _old_value(changed[key]), _new_value(changed[key])
        if _is_identity(old) or _is_identity(new):
            raise IdentityFieldError(
                f"work item {wi_id} rev {rev}: field {name} holds an identity value; it is refused"
            )
        history.fields.append(FieldChange(wi_id, rev, date, spelled[key], old, new))
    if not links or update.relations is None:
        return
    for action in ("added", "removed"):
        for rel in getattr(update.relations, action, None) or []:
            url = getattr(rel, "url", None)
            attributes = getattr(rel, "attributes", None) or {}
            history.links.append(
                LinkChange(
                    wi_id,
                    rev,
                    date,
                    action,
                    getattr(rel, "rel", None),
                    url,
                    relation_target_id(url) if _is_work_item_url(url) else None,
                    attributes.get("name") if isinstance(attributes, Mapping) else None,
                )
            )


def _field_updates(update: Any) -> Mapping[str, Any]:
    fields = getattr(update, "fields", None)
    return fields if isinstance(fields, Mapping) else {}


def _old_value(change: Any) -> Any:
    return None if change is None else getattr(change, "old_value", None)


def _new_value(change: Any) -> Any:
    return None if change is None else getattr(change, "new_value", None)


def _is_identity(value: Any) -> bool:
    if isinstance(value, str):
        return bool(_IDENTITY_TEXT.fullmatch(value))
    if isinstance(value, Mapping):
        return any(k in value for k in _IDENTITY_KEYS)
    return any(getattr(value, k, None) is not None for k in ("unique_name", "descriptor"))


def _is_work_item_url(url: str | None) -> bool:
    return bool(url) and "/_apis/wit/workitems/" in url.lower()
