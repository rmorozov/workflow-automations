"""Capture set resolution on synthetic snapshots: every BS-009 capture acceptance case."""

from __future__ import annotations

import hashlib
import itertools
from pathlib import Path

import pytest
import yaml

from workflow_automations.ado_common.snapshot import RawSnapshot, save_snapshot
from workflow_automations.backlog_sync.capture import (
    CaptureError,
    load_manifest,
    resolve_captures,
    run_resolve,
    tsv_cell,
)
from workflow_automations.backlog_sync.check import read_coverage
from workflow_automations.backlog_sync.cli import main
from workflow_automations.backlog_sync.identity import RegistryStore

COLLECTION = "https://ado.example/Coll"
PARENT = "System.LinkTypes.Hierarchy-Reverse"
CHILD = "System.LinkTypes.Hierarchy-Forward"
DEPENDS_ON = "System.LinkTypes.Dependency-Reverse"
REQUIRED_BY = "System.LinkTypes.Dependency-Forward"
AFFECTS = "Microsoft.VSTS.Common.Affects-Forward"
AFFECTED_BY = "Microsoft.VSTS.Common.Affects-Reverse"


def rel(name: str, target: int) -> dict:
    return {"rel": name, "url": f"{COLLECTION}/_apis/wit/workItems/{target}"}


def wi(ado_id: int, kind: str, rev: int = 1, number: str | None = None, rels=(), **fields) -> dict:
    f = {
        "System.Id": ado_id,
        "System.WorkItemType": kind,
        "System.Rev": rev,
        "System.Title": f"{kind} {ado_id}",
        "System.AreaPath": "Platform\\IPC",
        **fields,
    }
    if number:
        f["Custom.SpecNumber"] = number
    return {"id": ado_id, "fields": f, "relations": list(rels)}


def base_items() -> dict[int, dict]:
    """Epic 1 > Feature 2 > SRS 3, SRS 4 (4 depends on 3); Task 5 under 3; 3 affects 6."""
    return {
        1: wi(1, "Epic", number="EPIC-OS", rels=[rel(CHILD, 2)]),
        2: wi(
            2,
            "Feature",
            number="FEAT-IPC",
            rels=[rel(PARENT, 1), rel(CHILD, 3), rel(CHILD, 4)],
        ),
        3: wi(
            3,
            "Requirement",
            number="SRS-IPC-0001",
            rels=[rel(PARENT, 2), rel(REQUIRED_BY, 4), rel(CHILD, 5), rel(AFFECTS, 6)],
        ),
        4: wi(4, "Requirement", number="SRS-IPC-0002", rels=[rel(PARENT, 2), rel(DEPENDS_ON, 3)]),
        5: wi(5, "Task", rels=[rel(PARENT, 3)]),
        6: wi(6, "Requirement", number="SRS-SEC-0009", rels=[rel(AFFECTED_BY, 3)]),
    }


def write_capture(tmp: Path, cid: str, roots: list[int], items: list[dict], **extra) -> dict:
    snap = RawSnapshot(
        producer="test",
        source={"base_url": COLLECTION, "project": "Platform", "query_id": f"q-{cid}"},
        roots=roots,
        items=items,
        captured_at=extra.pop("captured_at", f"2026-12-0{len(cid) % 9 + 1}T00:00:00+00:00"),
        **extra,
    )
    path = tmp / f"{cid}.json"
    save_snapshot(snap, path, overwrite=True)
    return {
        "id": cid,
        "role": "spec",
        "query_id": f"q-{cid}",
        "file": path.name,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "captured_at": snap.captured_at,
    }


def write_manifest(tmp: Path, entries: list[dict], name: str = "capture.yaml") -> Path:
    doc = {
        "collection": COLLECTION + "/",
        "project": "Platform",
        "number_field": "Custom.SpecNumber",
        "number_prefixes": {"Requirement": "SRS-NEW", "Feature": "FEAT-NEW"},
        "traversal": {"ancestors": "required", "link_hops": 1},
        "captures": entries,
    }
    path = tmp / name
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def counter_mint():
    """Deterministic UUIDv7 values in call order (calls are in sorted identity order)."""
    counter = itertools.count(1)
    return lambda: f"0193a5f2-7c1e-7000-8000-{next(counter):012x}"


@pytest.fixture
def two_captures(tmp_path: Path):
    items = base_items()
    a = write_capture(
        tmp_path,
        "srs-a",
        [3],
        [items[i] for i in (3, 2, 1, 5, 6)],
        captured_at="2026-12-01T00:00:00+00:00",
    )
    b = write_capture(
        tmp_path,
        "srs-b",
        [4],
        [items[i] for i in (4, 3, 2, 1)],
        captured_at="2026-12-02T00:00:00+00:00",
    )
    return tmp_path, a, b


def outputs(out: Path) -> dict[str, str]:
    return {p.name: p.read_text(encoding="utf-8") for p in sorted(out.iterdir())}


def test_both_load_orders_give_the_same_items_and_registry(two_captures) -> None:
    tmp, a, b = two_captures
    results = []
    for order, entries in (("ab", [a, b]), ("ba", [b, a])):
        manifest = load_manifest(write_manifest(tmp, entries, f"capture-{order}.yaml"))
        store = RegistryStore(tmp / f"identity-{order}.tsv")
        run_resolve(manifest, store, tmp / f"out-{order}", mint=counter_mint())
        results.append((outputs(tmp / f"out-{order}"), store.path.read_text(encoding="utf-8")))
    assert results[0] == results[1]
    items = results[0][0]["items.tsv"]
    assert "\tRequirement\texported\t3\t" in items and "\tRequirement\texported\t4\t" in items


def test_dispositions_and_destinations(two_captures) -> None:
    tmp, a, b = two_captures
    res = resolve_captures(load_manifest(write_manifest(tmp, [a, b])))
    got = {i: (c.disposition, c.reason) for i, c in res.items.items()}
    assert got == {
        1: ("exported", "ancestor of 2"),
        2: ("exported", "ancestor of 3"),
        3: ("exported", "root"),
        4: ("exported", "root"),
        5: ("execution", "neighbour"),
        6: ("reference", "neighbour"),  # present in items, but never full by presence
    }
    edges = {(e.kind, e.source, e.target): (e.destination, e.detail) for e in res.edges}
    assert edges == {
        ("parent", 2, 1): ("written", "agreed"),
        ("parent", 3, 2): ("written", "agreed"),
        ("parent", 4, 2): ("written", "agreed"),
        ("parent", 5, 3): ("execution", "agreed"),  # the child Task: no file, no stub
        ("depends_on", 4, 3): ("written", "agreed"),
        ("affects", 3, 6): ("written", "agreed"),
    }
    assert res.blocks == []


def test_srs_child_task_leaves_only_an_execution_entry(two_captures) -> None:
    tmp, a, b = two_captures
    manifest = load_manifest(write_manifest(tmp, [a, b]))
    store = RegistryStore(tmp / "identity.tsv")
    result = run_resolve(manifest, store, tmp / "out", mint=counter_mint())
    task_uid = store.load().bindings[(COLLECTION, 5)].uid
    coverage = (tmp / "out/coverage.tsv").read_text(encoding="utf-8")
    srs_uid = store.load().bindings[(COLLECTION, 3)].uid
    task_rows = sorted(line for line in coverage.splitlines() if task_uid in line)
    assert task_rows == [
        f"edge\tparent:{task_uid}:{srs_uid}\texecution\tagreed",
        f"item\t{task_uid}\texecution\tneighbour",
    ]
    assert store.load().bindings[(COLLECTION, 5)].number == ""  # execution: no number
    # The coverage file is what BS-001 reads: canonical keys, every endpoint has a row.
    rows, findings, complete = read_coverage(tmp / "out/coverage.tsv")
    assert findings == [] and complete
    assert result.registry_version == 1


def test_higher_revision_wins_and_is_listed(two_captures) -> None:
    tmp, a, _ = two_captures
    items = base_items()
    newer = wi(3, "Requirement", rev=2, number="SRS-IPC-0001", rels=items[3]["relations"])
    newer["fields"]["System.Title"] = "renamed"
    c = write_capture(tmp, "srs-c", [3], [newer], captured_at="2026-11-30T00:00:00+00:00")
    for entries in ([a, c], [c, a]):
        res = resolve_captures(load_manifest(write_manifest(tmp, entries)))
        assert res.records[3].rev == 2 and res.records[3].fields["System.Title"] == "renamed"
        assert [(ch.ado_id, ch.revisions, ch.winner) for ch in res.changes] == [
            (3, (("srs-a", 1), ("srs-c", 2)), "srs-c")
        ]


def test_equal_revisions_with_different_content_fail(two_captures) -> None:
    tmp, a, _ = two_captures
    clash = base_items()[3]
    clash["fields"]["System.Title"] = "same rev, other text"
    c = write_capture(tmp, "srs-c", [3], [clash])
    with pytest.raises(CaptureError, match="work item 3 has revision 1 with different content"):
        resolve_captures(load_manifest(write_manifest(tmp, [a, c])))


def test_inaccessible_parent_is_unresolved_and_blocks_publication(tmp_path: Path) -> None:
    orphan = wi(10, "Requirement", number="SRS-X-0001", rels=[rel(PARENT, 11)])
    entry = write_capture(tmp_path, "srs-x", [10], [orphan], omitted=[11])
    capture = write_manifest(tmp_path, [entry])
    res = resolve_captures(load_manifest(capture))
    assert res.items[11].disposition == "unresolved"
    assert "inaccessible" in res.items[11].reason
    assert [e.destination for e in res.edges] == ["unresolved"]
    assert res.blocks and res.blocks[0].startswith("item 11:")

    argv = [
        "resolve",
        "--capture",
        str(capture),
        "--registry",
        str(tmp_path / "identity.tsv"),
        "--out",
        str(tmp_path / "out"),
    ]
    assert main(argv) == 1  # written, but not publishable
    assert '"blocked": true' in (tmp_path / "out/manifest.json").read_text(encoding="utf-8")


def test_moving_area_and_disclosure_keeps_uid_and_number(two_captures) -> None:
    tmp, a, b = two_captures
    store = RegistryStore(tmp / "identity.tsv")
    run_resolve(load_manifest(write_manifest(tmp, [a, b])), store, tmp / "out1")
    before = store.load().bindings[(COLLECTION, 4)]

    moved = base_items()[4]
    moved["fields"].update(
        {
            "System.Rev": 2,
            "System.AreaPath": "Platform\\Security",
            "Custom.Disclosure": "Restricted",
        }
    )
    c = write_capture(tmp, "srs-b2", [4], [moved], captured_at="2026-12-03T00:00:00+00:00")
    result = run_resolve(load_manifest(write_manifest(tmp, [a, c])), store, tmp / "out2")
    after = store.load().bindings[(COLLECTION, 4)]
    assert (after.uid, after.number) == (before.uid, before.number)
    assert (after.first_seen, after.last_seen) == ("srs-b", "srs-b2")
    assert result.registry_version == 2


def test_two_items_with_one_number_fail_naming_both(tmp_path: Path) -> None:
    x = wi(20, "Feature", number="FEAT-DUP")
    y = wi(21, "Feature", number="FEAT-DUP")
    entry = write_capture(tmp_path, "brq", [20, 21], [x, y])
    store = RegistryStore(tmp_path / "identity.tsv")
    with pytest.raises(Exception, match="FEAT-DUP is claimed by #20 and #21"):
        run_resolve(load_manifest(write_manifest(tmp_path, [entry])), store, tmp_path / "out")
    assert not store.path.exists() and not (tmp_path / "out").exists()


def test_missing_number_is_allocated_from_the_prefix(tmp_path: Path) -> None:
    items = [wi(30, "Feature", number="FEAT-NEW-0007"), wi(31, "Feature"), wi(32, "Feature")]
    entry = write_capture(tmp_path, "brq", [30, 31, 32], items)
    store = RegistryStore(tmp_path / "identity.tsv")
    run_resolve(load_manifest(write_manifest(tmp_path, [entry])), store, tmp_path / "out")
    numbers = {k[1]: b.number for k, b in store.load().bindings.items()}
    assert numbers == {30: "FEAT-NEW-0007", 31: "FEAT-NEW-0008", 32: "FEAT-NEW-0009"}


def link_removed_captures(tmp: Path):
    """A (rev 2, newer capture) no longer reports A -> B; B, only in the older one, does."""
    a1 = wi(40, "Requirement", number="SRS-L-0001", rels=[rel(DEPENDS_ON, 41)])
    a2 = wi(40, "Requirement", rev=2, number="SRS-L-0001")
    b1 = wi(41, "Requirement", number="SRS-L-0002", rels=[rel(REQUIRED_BY, 40)])
    old = write_capture(tmp, "old", [40, 41], [a1, b1], captured_at="2026-12-01T00:00:00+00:00")
    new = write_capture(tmp, "new", [40], [a2], captured_at="2026-12-02T00:00:00+00:00")
    return old, new


def test_removed_link_with_stale_other_end_is_unresolved_in_both_orders(tmp_path: Path) -> None:
    old, new = link_removed_captures(tmp_path)
    for entries in ([old, new], [new, old]):
        res = resolve_captures(load_manifest(write_manifest(tmp_path, entries)))
        [edge] = res.edges
        assert (edge.kind, edge.source, edge.target, edge.destination) == (
            "depends_on",
            40,
            41,
            "unresolved",
        )
        assert "not by 40" in edge.detail


def test_reparented_child_under_two_parents_is_unresolved(tmp_path: Path) -> None:
    child_old = wi(50, "Requirement", number="SRS-R-0001", rels=[rel(PARENT, 51)])
    p1 = wi(51, "Feature", number="FEAT-R1", rels=[rel(CHILD, 50)])
    p2 = wi(52, "Feature", number="FEAT-R2", rels=[rel(CHILD, 50)])
    old = write_capture(tmp_path, "old", [50], [child_old, p1], captured_at="2026-12-01T0:00")
    new = write_capture(tmp_path, "new", [52], [p2], captured_at="2026-12-02T0:00")
    for entries in ([old, new], [new, old]):
        res = resolve_captures(load_manifest(write_manifest(tmp_path, entries)))
        parents = {(e.source, e.target): e.destination for e in res.edges if e.kind == "parent"}
        assert parents == {(50, 51): "unresolved", (50, 52): "unresolved"}


def test_competing_run_wins_and_the_loser_recomputes_with_its_uids(two_captures) -> None:
    tmp, a, b = two_captures
    manifest = load_manifest(write_manifest(tmp, [a, b]))
    store = RegistryStore(tmp / "identity.tsv")
    winner: dict = {}

    def competitor(attempt: int) -> None:
        if attempt == 1:  # another exporter commits after we read version 0
            winner["result"] = run_resolve(manifest, store, tmp / "out-first", mint=counter_mint())

    other_mint = itertools.count(1000)
    result = run_resolve(
        manifest,
        store,
        tmp / "out-second",
        mint=lambda: f"0193a5f2-7c1e-7000-8000-{next(other_mint):012x}",
        before_commit=competitor,
    )
    assert winner["result"].registry_version == 1
    assert result.attempts == 2 and result.registry_version == 2
    first = (tmp / "out-first/coverage.tsv").read_text(encoding="utf-8")
    assert (tmp / "out-second/coverage.tsv").read_text(encoding="utf-8") == first
    assert not list(tmp.glob(".out-second.staging-*"))  # the losing attempt was discarded


def test_digest_mismatch_fails_before_reading(two_captures) -> None:
    tmp, a, b = two_captures
    a = {**a, "sha256": "0" * 64}
    with pytest.raises(CaptureError, match="digest mismatch"):
        resolve_captures(load_manifest(write_manifest(tmp, [a, b])))


def test_execution_capture_roots_are_execution_items(two_captures) -> None:
    tmp, a, _ = two_captures
    bug = wi(60, "Bug", rels=[rel(AFFECTS, 3)])
    entry = write_capture(tmp, "bugs", [60], [bug]) | {"role": "execution"}
    res = resolve_captures(load_manifest(write_manifest(tmp, [a, entry])))
    assert res.items[60].disposition == "execution"
    # SRS 3 is a full record that does not report the Bug's link: the ends disagree.
    [edge] = [e for e in res.edges if 60 in (e.source, e.target)]
    assert (edge.kind, edge.source, edge.target) == ("affects", 60, 3)
    assert edge.destination == "unresolved" and "not by 3" in edge.detail

    srs = base_items()[3]
    srs["relations"].append(rel(AFFECTED_BY, 60))
    a2 = write_capture(tmp, "srs-a2", [3], [srs, *[base_items()[i] for i in (2, 1, 5, 6)]])
    res = resolve_captures(load_manifest(write_manifest(tmp, [a2, entry])))
    [edge] = [e for e in res.edges if 60 in (e.source, e.target)]
    assert (edge.destination, edge.detail) == ("execution", "agreed")


def test_out_directory_must_be_empty(two_captures) -> None:
    tmp, a, b = two_captures
    (tmp / "out").mkdir()
    (tmp / "out/stale.txt").write_text("x", encoding="utf-8")
    with pytest.raises(CaptureError, match="not an empty directory"):
        run_resolve(
            load_manifest(write_manifest(tmp, [a, b])), RegistryStore(tmp / "r.tsv"), tmp / "out"
        )


# --- review of e9140a2: role boundary, first numbers --------------------------------


def test_execution_capture_cannot_widen_spec_scope(tmp_path: Path) -> None:
    srs = wi(70, "Requirement", number="SRS-E-0001")
    bug = wi(71, "Bug")  # disconnected: no links at all
    entry = write_capture(tmp_path, "exec", [70, 71], [srs, bug]) | {"role": "execution"}
    res = resolve_captures(load_manifest(write_manifest(tmp_path, [entry])))
    assert {i: (c.disposition, c.reason) for i, c in res.items.items()} == {
        70: ("excluded", "Requirement root of an execution capture"),
        71: ("execution", "execution root"),
    }
    assert res.edges == []

    # The same Requirement independently in spec scope is exported as a spec root.
    spec = write_capture(tmp_path, "srs", [70], [srs])
    res = resolve_captures(load_manifest(write_manifest(tmp_path, [entry, spec])))
    assert (res.items[70].disposition, res.items[70].reason) == ("exported", "root")


def test_execution_root_reached_as_spec_ancestor_is_exported(tmp_path: Path) -> None:
    feature = wi(80, "Feature", number="FEAT-E", rels=[rel(CHILD, 81)])
    srs = wi(81, "Requirement", number="SRS-E-0002", rels=[rel(PARENT, 80)])
    spec = write_capture(tmp_path, "srs", [81], [srs, feature])
    execution = write_capture(tmp_path, "exec", [80], [feature]) | {"role": "execution"}
    res = resolve_captures(load_manifest(write_manifest(tmp_path, [execution, spec])))
    assert (res.items[80].disposition, res.items[80].reason) == ("exported", "ancestor of 81")


@pytest.mark.parametrize("source_number", ["FEAT-A", None])
def test_unresolved_item_gets_its_first_number_later(tmp_path: Path, source_number) -> None:
    feature_fields = {"number": source_number} if source_number else {}
    srs = wi(90, "Requirement", number="SRS-U-0001", rels=[rel(PARENT, 91)])
    first = write_capture(tmp_path, "first", [90], [srs], omitted=[91])
    store = RegistryStore(tmp_path / "identity.tsv")
    run_resolve(load_manifest(write_manifest(tmp_path, [first], "c1.yaml")), store, tmp_path / "o1")
    blank = store.load().bindings[(COLLECTION, 91)]
    assert blank.number == ""

    feature = wi(91, "Feature", rels=[rel(CHILD, 90)], **feature_fields)
    second = write_capture(tmp_path, "second", [90], [srs, feature])
    result = run_resolve(
        load_manifest(write_manifest(tmp_path, [second], "c2.yaml")), store, tmp_path / "o2"
    )
    bound = store.load().bindings[(COLLECTION, 91)]
    expected = source_number or "FEAT-NEW-0001"
    assert (bound.uid, bound.number) == (blank.uid, expected)
    assert f"\t{expected}\tFeature\texported\t91\t" in (tmp_path / "o2/items.tsv").read_text()
    assert any("first number" in note for note in result.notes)

    # Replay keeps both; a later source number change is only noted.
    run_resolve(
        load_manifest(write_manifest(tmp_path, [second], "c2.yaml")), store, tmp_path / "o3"
    )
    assert store.load().bindings[(COLLECTION, 91)] == bound


def test_first_number_collision_fails(tmp_path: Path) -> None:
    srs = wi(90, "Requirement", number="SRS-U-0001", rels=[rel(PARENT, 91)])
    first = write_capture(tmp_path, "first", [90], [srs], omitted=[91])
    store = RegistryStore(tmp_path / "identity.tsv")
    run_resolve(load_manifest(write_manifest(tmp_path, [first], "c1.yaml")), store, tmp_path / "o1")
    clash = wi(91, "Feature", number="SRS-U-0001", rels=[rel(CHILD, 90)])
    second = write_capture(tmp_path, "second", [90], [srs, clash])
    with pytest.raises(Exception, match="SRS-U-0001 of #91 is already bound to #90"):
        run_resolve(
            load_manifest(write_manifest(tmp_path, [second], "c2.yaml")), store, tmp_path / "o2"
        )


def test_untyped_inaccessible_execution_root_blocks_until_resolved(tmp_path: Path) -> None:
    hidden = write_capture(tmp_path, "exec1", [3], [], omitted=[3]) | {"role": "execution"}
    stray = wi(70, "Requirement", number="SRS-E-0001")
    known = write_capture(tmp_path, "exec2", [70], [stray]) | {"role": "execution"}
    res = resolve_captures(load_manifest(write_manifest(tmp_path, [hidden, known])))
    assert (res.items[3].disposition, res.items[3].reason) == (
        "unresolved",
        "execution root, inaccessible (omitted by ADO)",
    )
    assert res.items[70].disposition == "excluded"  # a known stray Requirement stays out
    assert res.blocks == ["item 3: execution root, inaccessible (omitted by ADO)"]

    # A later capture that can read it resolves the type: a Task is an execution item.
    task = wi(3, "Task")
    later = write_capture(tmp_path, "exec3", [3], [task]) | {"role": "execution"}
    res = resolve_captures(load_manifest(write_manifest(tmp_path, [hidden, later, known])))
    assert res.items[3].disposition == "execution" and res.blocks == []


def test_reserved_prefix_fails_the_run_and_leaves_the_registry(tmp_path: Path) -> None:
    entry = write_capture(tmp_path, "brq", [30], [wi(30, "Feature", number="NEW-1")])
    store = RegistryStore(tmp_path / "identity.tsv")
    capture = write_manifest(tmp_path, [entry])
    argv = ["resolve", "--capture", str(capture), "--registry", str(store.path)]
    assert main([*argv, "--out", str(tmp_path / "out")]) == 3
    assert not store.path.exists() and not (tmp_path / "out").exists()

    doc = yaml.safe_load(capture.read_text(encoding="utf-8"))
    doc["number_prefixes"] = {"Feature": "NEW"}
    capture.write_text(yaml.safe_dump(doc), encoding="utf-8")
    with pytest.raises(CaptureError, match="prefix 'NEW' for Feature"):
        load_manifest(capture)


@pytest.mark.parametrize("brk", ["\n", "\r\n", "\r", "\t", "\v", "\f", "\x85", " ", " "])
def test_tsv_cells_never_split_a_row(brk: str) -> None:
    cell = tsv_cell(f"a{brk}b")
    assert cell == "a b"
    assert len(f"x\t{cell}\ty".splitlines()) == 1
    assert len(f"x\t{cell}\ty".split("\t")) == 3
