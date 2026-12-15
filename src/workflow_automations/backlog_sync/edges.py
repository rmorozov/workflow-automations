"""Typed edges: ADO reference names to canonical edges, and payload-first placement.

See docs/specs/backlog-sync.md "Typed edges". One canonical edge per ADO link,
``(kind, from, to)``. Placement decides which file stores it: an endpoint with a full
file in the tree being written, the open one first (boundary rule), then the canonical
"stored on" end, or the smaller uid for ``related``. When the chosen file is not the
canonical end, the inverse key is used, so moving an edge never flips its direction.
"""

from __future__ import annotations

from dataclasses import dataclass

from workflow_automations.ado_common import relations as r
from workflow_automations.backlog_sync.model import LINK_KINDS

# ADO reference name -> (kind, the reporting item is the canonical "from" end?).
REFERENCE_KINDS: dict[str, tuple[str, bool]] = {
    r.HIERARCHY_REVERSE: ("parent", True),  # reporter is the child
    r.HIERARCHY_FORWARD: ("parent", False),  # reporter is the parent
    r.DEPENDENCY_REVERSE: ("depends_on", True),  # reporter depends on the target
    r.DEPENDENCY_FORWARD: ("depends_on", False),
    r.BLOCKS_REVERSE: ("blocked_by", True),  # the target blocks the reporter
    r.BLOCKS_FORWARD: ("blocked_by", False),
    r.AFFECTS_FORWARD: ("affects", True),  # reporter affects the target
    r.AFFECTS_REVERSE: ("affects", False),
    r.TESTED_BY_REVERSE: ("tests", True),  # reporter tests the target
    r.TESTED_BY_FORWARD: ("tests", False),
    r.DUPLICATE_REVERSE: ("duplicate_of", True),  # reporter is the duplicate
    r.DUPLICATE_FORWARD: ("duplicate_of", False),
    r.RELATED: ("related", True),
}
assert set(REFERENCE_KINDS) <= set(r.LINK_TYPES)
assert {kind for kind, _ in REFERENCE_KINDS.values()} == set(LINK_KINDS)

# Key order in written front matter: canonical key, then its inverse, per kind.
KEY_ORDER: tuple[str, ...] = tuple(
    dict.fromkeys(key for canonical, inverse in LINK_KINDS.values() for key in (canonical, inverse))
)


@dataclass(frozen=True)
class End:
    """One endpoint as the tree writer sees it."""

    uid: str
    number: str
    tier: str | None  # tier of its full file, None when it has none (a stub or nothing)

    @property
    def full(self) -> bool:
        return self.tier is not None


@dataclass(frozen=True)
class Placement:
    """Where an edge is written: the writer's file, under ``key``, pointing at ``target``."""

    writer: End
    key: str
    target: End


def place(kind: str, source: End, target: End) -> Placement | None:
    """Payload-first placement of the canonical edge ``(kind, source, target)``.

    ``None`` when neither endpoint has a full file: the edge has no writable endpoint and
    is ``withheld``.
    """
    full = [end for end in (source, target) if end.full]
    if not full:
        return None
    if len(full) == 2 and source.tier != target.tier:
        writer = source if source.tier == "open" else target  # boundary: the open end
    elif len(full) == 2:
        if kind == "related":
            writer = min(source, target, key=lambda e: e.uid)
        else:
            writer = source  # the "stored on" end is the canonical from end
    else:
        writer = full[0]
    canonical, inverse = LINK_KINDS[kind]
    if writer is source:
        return Placement(source, canonical, target)
    return Placement(target, inverse, source)
