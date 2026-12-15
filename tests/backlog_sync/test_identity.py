"""Identity registry: format, conflicts, minting and compare-and-swap (BS-009)."""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest

from workflow_automations.backlog_sync.identity import (
    Binding,
    CommitConflict,
    Registry,
    RegistryError,
    RegistryStore,
    Sighting,
    bind,
    format_registry,
    parse_registry,
    uuid7,
)

C = "https://ado.example/Coll"
U1 = "0193a5f2-7c1e-7000-8000-000000000001"
U2 = "0193a5f2-7c1e-7000-8000-000000000002"

REGISTRY = (
    "# backlog-sync identity registry version 4\n"
    "collection\tado_id\tuid\tnumber\tfirst_seen\tlast_seen\n"
    f"{C}\t7\t{U1}\tSRS-IPC-0001\tcap-1\tcap-2\n"
    f"{C}\t9\t{U2}\t\tcap-2\tcap-2\n"
)


def test_uuid7_is_canonical_version_7() -> None:
    value = uuid7(now_ms=1_734_000_000_000, rand=bytes(range(10)))
    parsed = uuid.UUID(value)
    assert parsed.version == 7 and str(parsed) == value
    assert int(value[:8] + value[9:13], 16) == 1_734_000_000_000
    assert uuid7() != uuid7()


def test_registry_round_trips_literally() -> None:
    registry = parse_registry(REGISTRY)
    assert registry.version == 4
    assert registry.bindings[(C, 9)].number == ""
    assert format_registry(registry) == REGISTRY


@pytest.mark.parametrize(
    ("row", "message"),
    [
        (f"{C}\t8\t{U1}\tSRS-IPC-0002\tc\tc", f"uid {U1} is bound to #7 and #8"),
        (f"{C}\t8\t0193a5f2-7c1e-7000-8000-000000000003\tSRS-IPC-0001\tc\tc", "number SRS-IPC"),
        (f"{C}\t7\t0193a5f2-7c1e-7000-8000-000000000003\tSRS-IPC-0009\tc\tc", "bound twice"),
        (f"{C}\t8\t{U1.upper()}\tSRS-IPC-0002\tc\tc", "not a UUIDv7"),
        (f"{C}\t08\t0193a5f2-7c1e-7000-8000-000000000003\tSRS-IPC-0002\tc\tc", "not a work"),
    ],
)
def test_conflicting_bindings_fail_at_load(row: str, message: str) -> None:
    with pytest.raises(RegistryError, match=message):
        parse_registry(REGISTRY + row + "\n")


def sighting(ado_id: int, number: str | None = None, kind: str | None = "Requirement"):
    return Sighting(C, ado_id, kind, number, "cap-3", "cap-3")


def test_known_identity_keeps_uid_and_number_whatever_the_source_says() -> None:
    registry = parse_registry(REGISTRY)
    bound, notes = bind(registry, [sighting(7, "SRS-OTHER-0001")], {"Requirement": "SRS-IPC"})
    b = bound.bindings[(C, 7)]
    assert (b.uid, b.number, b.first_seen, b.last_seen) == (U1, "SRS-IPC-0001", "cap-1", "cap-3")
    assert "registered number is kept" in notes[0]
    assert bound.version == 4  # binding never bumps the version; only a commit does


def test_new_identities_are_minted_in_sorted_order_with_next_free_numbers() -> None:
    registry = parse_registry(REGISTRY)
    minted = iter(["0193a5f2-7c1e-7000-8000-00000000000a", "0193a5f2-7c1e-7000-8000-00000000000b"])
    bound, _ = bind(
        registry, [sighting(12), sighting(11)], {"Requirement": "SRS-IPC"}, lambda: next(minted)
    )
    assert bound.bindings[(C, 11)].uid.endswith("a") and bound.bindings[(C, 12)].uid.endswith("b")
    assert bound.bindings[(C, 11)].number == "SRS-IPC-0002"
    assert bound.bindings[(C, 12)].number == "SRS-IPC-0003"


def test_number_already_bound_to_another_identity_fails() -> None:
    with pytest.raises(RegistryError, match="SRS-IPC-0001 of #20 is already bound to #7"):
        bind(parse_registry(REGISTRY), [sighting(20, "SRS-IPC-0001")], {})


def test_spec_item_without_number_or_prefix_fails() -> None:
    with pytest.raises(RegistryError, match="no prefix for Requirement"):
        bind(parse_registry(REGISTRY), [sighting(20)], {})


def test_compare_and_swap(tmp_path: Path) -> None:
    store = RegistryStore(tmp_path / "identity.tsv")
    assert store.load().version == 0
    one = Registry(0, {(C, 7): Binding(C, 7, U1, "SRS-IPC-0001", "c", "c")})
    assert store.commit(one, 0).version == 1
    with pytest.raises(CommitConflict, match="at version 1, this run read 0"):
        store.commit(one, 0)
    assert store.load().version == 1
    (tmp_path / "identity.tsv.lock").write_text("", encoding="utf-8")
    with pytest.raises(CommitConflict, match="being committed"):
        store.commit(one, 1)
    assert store.load().version == 1


@pytest.mark.parametrize(
    ("sightings", "prefixes", "message"),
    [
        ([sighting(12, "NEW-1")], {}, "'NEW-1' is not a readable number .NEW- is reserved"),
        ([sighting(12)], {"Requirement": "NEW"}, "prefix 'NEW' for Requirement"),
    ],
)
def test_reserved_new_prefix_is_never_bound(tmp_path: Path, sightings, prefixes, message) -> None:
    store = RegistryStore(tmp_path / "identity.tsv")
    store.path.write_text(REGISTRY, encoding="utf-8")
    with pytest.raises(RegistryError, match=message):
        bind(store.load(), sightings, prefixes)
    assert store.path.read_text(encoding="utf-8") == REGISTRY  # nothing committed


def test_registry_rejects_a_bound_provisional_number() -> None:
    row = f"{C}\t8\t0193a5f2-7c1e-7000-8000-000000000003\tNEW-0001\tc\tc\n"
    with pytest.raises(RegistryError, match="'NEW-0001' is not a readable number"):
        parse_registry(REGISTRY + row)
