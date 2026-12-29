"""Payload-first edge placement (BS-002)."""

from __future__ import annotations

import pytest

from workflow_automations.backlog_sync.edges import REFERENCE_KINDS, End, place
from workflow_automations.backlog_sync.model import LINK_KINDS

OPEN_A = End("0193a5f2-7c1e-7000-8000-000000000001", "SRS-A", "open")
OPEN_B = End("0193a5f2-7c1e-7000-8000-000000000002", "SRS-B", "open")
RESTRICTED = End("0193a5f2-7c1e-7000-8000-000000000003", "SRS-R", "restricted")
STUB = End("0193a5f2-7c1e-7000-8000-000000000000", "SRS-S", None)


def test_every_kind_has_both_reference_ends() -> None:
    kinds = {}
    for kind, is_from in REFERENCE_KINDS.values():
        kinds.setdefault(kind, set()).add(is_from)
    assert set(kinds) == set(LINK_KINDS)
    assert all(ends == {True, False} for k, ends in kinds.items() if k != "related")


@pytest.mark.parametrize(
    ("kind", "source", "target", "writer", "key"),
    [
        ("depends_on", OPEN_A, OPEN_B, OPEN_A, "depends_on"),  # canonical end
        ("depends_on", RESTRICTED, OPEN_A, OPEN_A, "required_by"),  # boundary: open end
        ("depends_on", OPEN_A, RESTRICTED, OPEN_A, "depends_on"),
        ("parent", RESTRICTED, OPEN_A, OPEN_A, "children"),
        ("depends_on", STUB, OPEN_A, OPEN_A, "required_by"),  # payload first
        ("related", OPEN_B, OPEN_A, OPEN_A, "related"),  # smaller uid
        ("related", RESTRICTED, STUB, RESTRICTED, "related"),  # whatever the uid order
        ("tests", OPEN_A, RESTRICTED, OPEN_A, "tests"),
        ("duplicate_of", RESTRICTED, OPEN_B, OPEN_B, "duplicated_by"),
    ],
)
def test_placement(kind, source, target, writer, key) -> None:
    placement = place(kind, source, target)
    assert (placement.writer, placement.key) == (writer, key)
    assert placement.target == (target if writer is source else source)


def test_no_full_endpoint_means_withheld() -> None:
    assert place("affects", STUB, End(STUB.uid[:-1] + "9", "SRS-T", None)) is None
