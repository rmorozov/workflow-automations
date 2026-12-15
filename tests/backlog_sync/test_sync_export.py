"""Export from a synthetic capture set to both item trees: every BS-002 acceptance case."""

from __future__ import annotations

import hashlib
import itertools
from pathlib import Path

import pytest
import yaml

from workflow_automations.ado_common.snapshot import RawSnapshot, save_snapshot
from workflow_automations.backlog_sync.capture import CaptureError, load_manifest, run_resolve
from workflow_automations.backlog_sync.check import check_combined, check_open, read_coverage
from workflow_automations.backlog_sync.cli import main
from workflow_automations.backlog_sync.edges import REFERENCE_KINDS
from workflow_automations.backlog_sync.export import ExportOptions, export_stage
from workflow_automations.backlog_sync.identity import RegistryStore

COLLECTION = "https://ado.example/Coll"
REF_FOR = {}  # kind -> (reference name on the from end, on the to end)
for _ref, (_kind, _from) in REFERENCE_KINDS.items():
    REF_FOR.setdefault(_kind, [None, None])[0 if _from else 1] = _ref


def wi(ado_id: int, kind: str, number: str | None = None, **fields) -> dict:
    f = {
        "System.Id": ado_id,
        "System.WorkItemType": kind,
        "System.Rev": 1,
        "System.Title": f"{kind} {ado_id}",
        "System.AreaPath": "Platform\\IPC",
        "Custom.Disclosure": "Open",
    }
    f.update(fields)
    if number:
        f["Custom.SpecNumber"] = number
    return {"id": ado_id, "fields": f, "relations": []}


def link_all(items: dict[int, dict], links: list[tuple[str, int, int]]) -> None:
    """Report every canonical link from both ends, as ADO does."""
    for kind, a, b in links:
        from_ref, to_ref = REF_FOR[kind]
        if kind == "related":
            from_ref = to_ref = REF_FOR["related"][0]
        for owner, other, ref in ((a, b, from_ref), (b, a, to_ref)):
            if owner in items:
                url = f"{COLLECTION}/_apis/wit/workItems/{other}"
                items[owner]["relations"].append({"rel": ref, "url": url})


def capture(tmp: Path, roots: list[int], items: dict[int, dict], name="srs") -> Path:
    snap = RawSnapshot(
        producer="test",
        source={"base_url": COLLECTION, "project": "Platform", "query_id": "q"},
        roots=roots,
        items=list(items.values()),
        captured_at="2026-12-01T00:00:00+00:00",
    )
    path = tmp / f"{name}.json"
    save_snapshot(snap, path, overwrite=True)
    manifest = {
        "collection": COLLECTION,
        "project": "Platform",
        "number_field": "Custom.SpecNumber",
        "captures": [
            {
                "id": name,
                "role": "spec",
                "query_id": "q",
                "file": path.name,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "captured_at": snap.captured_at,
            }
        ],
    }
    out = tmp / "capture.yaml"
    out.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    return out


def mint():
    counter = itertools.count(1)
    return lambda: f"0193a5f2-7c1e-7000-8000-{next(counter):012x}"


def export(tmp: Path, manifest: Path, options: ExportOptions | None = None, out="out"):
    options = options or ExportOptions()
    store = RegistryStore(tmp / "identity.tsv")
    run_resolve(load_manifest(manifest), store, tmp / out, mint=mint(), stage=export_stage(options))
    return tmp / out, store.load()


def front(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    return yaml.safe_load(text.split("---\n")[1])


def assert_checks_pass(out: Path) -> None:
    assert check_open(out / "open") == []
    assert check_combined(out / "open", out / "restricted", out / "coverage.tsv") == []


# --- byte-for-byte ---------------------------------------------------------------------


def test_small_capture_exports_byte_for_byte(tmp_path: Path) -> None:
    items = {
        1: wi(1, "Epic", "EPIC-OS"),
        2: wi(2, "Feature", "FEAT-IPC", **{"Custom.LikeC4": "kernel.ipc"}),
        3: wi(
            3,
            "Requirement",
            "SRS-IPC-0001",
            **{
                "System.Title": "Port capacity: 64 messages",
                "System.Description": "<div>A port holds <b>64</b> messages.</div>",
                "Microsoft.VSTS.Common.AcceptanceCriteria": "<ul><li>AC-1: rejects</li></ul>",
            },
        ),
    }
    link_all(items, [("parent", 2, 1), ("parent", 3, 2)])
    out, _ = export(tmp_path, capture(tmp_path, [3], items))
    u = "0193a5f2-7c1e-7000-8000-00000000000{}".format
    assert (out / "open/spec/epics/EPIC-OS.md").read_text() == (
        f"---\nuid: {u(1)}\nnumber: EPIC-OS\ntype: Epic\ntier: open\ntitle: Epic 1\n---\n"
    )
    assert (out / "open/spec/features/FEAT-IPC/feature.md").read_text() == (
        f"---\nuid: {u(2)}\nnumber: FEAT-IPC\ntype: Feature\ntier: open\ntitle: Feature 2\n"
        "likec4:\n- kernel.ipc\nparent: '[[EPIC-OS]]'\n---\n"
    )
    assert (out / "open/spec/features/FEAT-IPC/SRS-IPC-0001.md").read_text() == (
        f"---\nuid: {u(3)}\nnumber: SRS-IPC-0001\ntype: Requirement\ntier: open\n"
        "title: 'Port capacity: 64 messages'\nparent: '[[FEAT-IPC]]'\n---\n"
        "<!-- field: Description -->\nA port holds **64** messages.\n\n"
        "<!-- field: AcceptanceCriteria -->\n- AC-1: rejects\n"
    )
    assert sorted(p.relative_to(out).as_posix() for p in out.rglob("*") if p.is_file()) == [
        "coverage.tsv",
        "export.json",
        "export.tsv",
        "fields.tsv",
        "items.tsv",
        "manifest.json",
        "open/spec/epics/EPIC-OS.md",
        "open/spec/features/FEAT-IPC/SRS-IPC-0001.md",
        "open/spec/features/FEAT-IPC/feature.md",
        "report.json",
    ]
    fields = (out / "fields.tsv").read_text().splitlines()[1:]
    assert [row.split("\t")[1:3] for row in fields] == [
        ["AcceptanceCriteria", "exact"],
        ["Description", "exact"],
    ]
    assert_checks_pass(out)


# --- the mixed fixture -------------------------------------------------------------------


def mixed(neighbour: int = 20) -> tuple[dict[int, dict], list[int]]:
    R = {"Custom.Disclosure": "Restricted"}
    items = {
        1: wi(1, "Epic", "EPIC-OS"),
        2: wi(2, "Feature", "FEAT-A", **{"Custom.LikeC4": "kernel.ipc"}),
        3: wi(3, "Feature", "FEAT-B", **{"Custom.LikeC4": "kernel.ipc"}),
        4: wi(4, "Feature", "FEAT-C"),
        5: wi(5, "Feature", "FEAT-D"),
        6: wi(6, "Feature", "FEAT-SEC", **R, **{"Custom.LikeC4": "kernel.ipc; kernel.sec"}),
        10: wi(10, "Requirement", "SRS-A-1"),
        11: wi(11, "Requirement", "SRS-B-1", **{"System.Description": "<p>B</p>"}),
        12: wi(
            12,
            "Requirement",
            "SRS-C-1",
            **{"System.Description": "<p>C</p>", "Microsoft.VSTS.Common.AcceptanceCriteria": ""},
        ),
        13: wi(
            13,
            "Requirement",
            "SRS-D-1",
            **{"System.Description": "<table><tr><td>a</td><td>b</td></tr></table>"},
        ),
        14: wi(14, "Requirement", "SRS-SEC-1", **R),
        15: wi(15, "Requirement", "SRS-SEC-2", **R),
        neighbour: wi(neighbour, "Requirement", "SRS-N-1"),
        21: wi(21, "Requirement", "SRS-N-2"),
        30: wi(30, "Test Case", "TC-A-1"),
    }
    link_all(
        items,
        [
            ("parent", 2, 1),
            ("parent", 3, 1),
            ("parent", 4, 1),
            ("parent", 5, 1),
            ("parent", 6, 1),  # restricted child of an open parent
            ("parent", 10, 2),
            ("parent", 11, 3),
            ("parent", 12, 4),
            ("parent", 13, 5),
            ("parent", 14, 6),
            ("parent", 15, 6),
            ("depends_on", 14, 10),  # open predecessor of a restricted successor
            ("depends_on", 11, 15),  # restricted predecessor of an open successor
            ("related", 12, 13),
            ("duplicate_of", 13, 12),
            ("related", 14, neighbour),  # restricted SRS related to a filtered neighbour
            ("depends_on", 21, 12),  # canonical end is a reference stub
            ("tests", 30, 10),
        ],
    )
    return items, [10, 11, 12, 13, 14, 15, 30]


@pytest.fixture
def mixed_out(tmp_path: Path):
    items, roots = mixed()
    out, registry = export(tmp_path, capture(tmp_path, roots, items))
    return out, {b.ado_id: b for b in registry.bindings.values()}


def test_mixed_export_passes_both_checks(mixed_out) -> None:
    out, _ = mixed_out
    assert_checks_pass(out)  # check_combined compares the disk edges with `written` rows


def test_features_get_paths_by_number_whatever_their_mapping(mixed_out) -> None:
    out, _ = mixed_out
    for number, srs in (("FEAT-A", "SRS-A-1"), ("FEAT-B", "SRS-B-1"), ("FEAT-C", "SRS-C-1")):
        assert (out / f"open/spec/features/{number}/feature.md").is_file()
        child = front(out / f"open/spec/features/{number}/{srs}.md")
        assert child["parent"] == f"[[{number}]]"
    assert front(out / "open/spec/features/FEAT-D/SRS-D-1.md")["parent"] == "[[FEAT-D]]"
    sec = front(out / "restricted/spec/features/FEAT-SEC/feature.md")
    assert sec["likec4"] == ["kernel.ipc", "kernel.sec"] and "parent" not in sec
    assert front(out / "restricted/spec/features/FEAT-SEC/SRS-SEC-1.md")["parent"] == (
        "[[FEAT-SEC]]"
    )


def test_boundary_edges_sit_on_the_open_end_without_flipping(mixed_out) -> None:
    out, ids = mixed_out
    epic = front(out / "open/spec/epics/EPIC-OS.md")
    assert epic["children"] == ["[[FEAT-SEC]]"]  # restricted child of the open Epic
    assert front(out / "open/spec/features/FEAT-A/feature.md")["parent"] == "[[EPIC-OS]]"
    a = front(out / "open/spec/features/FEAT-A/SRS-A-1.md")
    assert a["required_by"] == ["[[SRS-SEC-1]]"]  # open predecessor of a restricted item
    b = front(out / "open/spec/features/FEAT-B/SRS-B-1.md")
    assert b["depends_on"] == ["[[SRS-SEC-2]]"]  # the opposite orientation
    for n in (6, 14, 15):  # mirror stubs in open, none in restricted
        stub = front(out / f"open/spec/stubs/{ids[n].uid}.md")
        assert (stub["stub"], stub["tier"]) == ("mirror", "restricted")
    sec2 = front(out / "restricted/spec/features/FEAT-SEC/SRS-SEC-2.md")
    assert "required_by" not in sec2 and "depends_on" not in sec2


def test_symmetric_and_reported_twice_links_are_stored_once(mixed_out) -> None:
    out, ids = mixed_out
    c = front(out / "open/spec/features/FEAT-C/SRS-C-1.md")
    d = front(out / "open/spec/features/FEAT-D/SRS-D-1.md")
    assert c["related"] == ["[[SRS-D-1]]"] and "related" not in d  # smaller uid holds it
    assert d["duplicate_of"] == ["[[SRS-C-1]]"] and "duplicated_by" not in c
    assert c["required_by"] == ["[[SRS-N-2]]"]  # canonical end is a reference stub
    stub = front(out / f"open/spec/stubs/{ids[21].uid}.md")
    assert (stub["stub"], stub["tier"]) == ("reference", "withheld")
    tc = front(out / "open/test-cases/TC-A-1.md")
    assert tc["tests"] == ["[[SRS-A-1]]"]


@pytest.mark.parametrize("neighbour", [20, 7])  # neighbour uid after / before the SRS
def test_related_to_filtered_neighbour_sits_on_the_srs(tmp_path: Path, neighbour: int) -> None:
    items, roots = mixed(neighbour)
    out, registry = export(tmp_path, capture(tmp_path, roots, items))
    ids = {b.ado_id: b for b in registry.bindings.values()}
    sec = front(out / "restricted/spec/features/FEAT-SEC/SRS-SEC-1.md")
    assert sec["related"] == ["[[SRS-N-1]]"]
    stub = front(out / f"restricted/spec/stubs/{ids[neighbour].uid}.md")
    assert stub["stub"] == "reference"
    assert_checks_pass(out)


def test_absent_and_empty_fields_and_lossy_table(mixed_out) -> None:
    out, ids = mixed_out
    b = (out / "open/spec/features/FEAT-B/SRS-B-1.md").read_text()
    c = (out / "open/spec/features/FEAT-C/SRS-C-1.md").read_text()
    assert "AcceptanceCriteria" not in b  # absent in ADO
    assert c.endswith("<!-- field: AcceptanceCriteria -->\n")  # empty in ADO
    rows = {
        tuple(r.split("\t")[:2]): r.split("\t")[2]
        for r in (out / "fields.tsv").read_text().splitlines()[1:]
    }
    assert rows[(ids[13].uid, "Description")] == "lossy"
    assert rows[(ids[12].uid, "Description")] == "exact"
    assert rows[(ids[12].uid, "AcceptanceCriteria")] == "exact"


def test_coverage_counts_every_edge_once(mixed_out) -> None:
    out, ids = mixed_out
    rows, findings, complete = read_coverage(out / "coverage.tsv")
    assert findings == [] and complete
    assert all(len(d) == 1 for d in rows["edge"].values())
    assert len(rows["edge"]) == 18
    assert rows["item"][ids[14].uid] == ["mirror"] and rows["item"][ids[10].uid] == ["exported"]
    assert rows["item"][ids[21].uid] == ["reference"]


# --- withheld mandatory parents --------------------------------------------------------


def held_case(child_tier: str) -> tuple[dict[int, dict], list[int]]:
    """Feature 40 > UserStory 42 > SRS 43; the story's tier differs from the Feature's."""
    parent_tier = "Restricted" if child_tier == "Open" else "Open"
    items = {
        40: wi(40, "Feature", "FEAT-H", **{"Custom.Disclosure": parent_tier}),
        41: wi(41, "Requirement", "SRS-H-0", **{"Custom.Disclosure": parent_tier}),
        42: wi(42, "User Story", "US-H", **{"Custom.Disclosure": child_tier}),
        43: wi(43, "Requirement", "SRS-H-1", **{"Custom.Disclosure": child_tier}),
        44: wi(44, "Requirement", "SRS-H-2", **{"Custom.Disclosure": parent_tier}),
    }
    link_all(
        items,
        [
            ("parent", 41, 40),
            ("parent", 42, 40),
            ("parent", 43, 42),
            ("parent", 44, 40),
            ("affects", 44, 43),
        ],
    )
    return items, [41, 42, 43, 44]


@pytest.mark.parametrize("child_tier", ["Open", "Restricted"])
def test_withheld_mandatory_parent_holds_the_child_back(tmp_path: Path, child_tier: str) -> None:
    items, roots = held_case(child_tier)
    options = ExportOptions(withhold_kinds=frozenset({"parent"}))
    out, registry = export(tmp_path, capture(tmp_path, roots, items), options)
    ids = {b.ado_id: b for b in registry.bindings.values()}
    rows, _, _ = read_coverage(out / "coverage.tsv")
    for held in (42, 43):  # the story and its descendant in the same tier
        assert rows["item"][ids[held].uid] == ["reference"]
        assert not list(out.rglob(f"{ids[held].number}.md"))
        assert not list(out.rglob("story.md"))
    assert rows["edge"][f"parent:{ids[42].uid}:{ids[40].uid}"] == ["withheld"]
    assert "held back" in (out / "export.json").read_text()
    assert_checks_pass(out)


def test_withheld_relationship_leaves_no_trace(tmp_path: Path) -> None:
    items, roots = held_case("Open")
    options = ExportOptions(withhold_kinds=frozenset({"parent"}))
    out, registry = export(tmp_path, capture(tmp_path, roots, items), options)
    feat = registry.bindings[(COLLECTION, 40)]
    for path in (out / "open").rglob("*.md"):
        text = path.read_text()
        assert "FEAT-H" not in text and feat.uid not in path.name


# --- output directory --------------------------------------------------------------------


def test_refuses_non_empty_output_without_overwrite(tmp_path: Path) -> None:
    items, roots = mixed()
    manifest = capture(tmp_path, roots, items)
    out = tmp_path / "out"
    out.mkdir()
    (out / "keep.txt").write_text("x", encoding="utf-8")
    argv = ["export", "--capture", str(manifest), "--registry", str(tmp_path / "id.tsv")]
    assert main([*argv, "--out", str(out)]) == 3
    assert (out / "keep.txt").exists()
    assert main([*argv, "--out", str(out), "--overwrite"]) == 0
    assert not (out / "keep.txt").exists() and (out / "manifest.json").exists()
    assert_checks_pass(out)


def test_overwrite_never_deletes_inputs(tmp_path: Path) -> None:
    items, roots = mixed()
    manifest = capture(tmp_path, roots, items)
    with pytest.raises(CaptureError, match="holds the input"):
        run_resolve(
            load_manifest(manifest),
            RegistryStore(tmp_path / "id.tsv"),
            tmp_path,
            stage=export_stage(ExportOptions()),
            overwrite=True,
        )
    assert manifest.exists()


@pytest.mark.parametrize("with_export", [False, True], ids=["resolve", "export"])
def test_output_created_during_the_run_is_left_alone(tmp_path: Path, with_export: bool) -> None:
    items, roots = mixed()
    manifest = load_manifest(capture(tmp_path, roots, items))
    out = tmp_path / "out"

    def competitor(attempt: int) -> None:  # a second writer fills the absent output
        out.mkdir()
        (out / "notes").write_text("theirs", encoding="utf-8")

    stage = export_stage(ExportOptions()) if with_export else None
    store = RegistryStore(tmp_path / "id.tsv")
    with pytest.raises(CaptureError, match="left untouched"):
        run_resolve(manifest, store, out, mint=mint(), before_commit=competitor, stage=stage)
    assert sorted(p.name for p in out.iterdir()) == ["notes"]
    assert (out / "notes").read_text(encoding="utf-8") == "theirs"
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".out.")]
    assert store.load().version == 1  # identities are committed; a rerun exposes them


PRE_CASES = {
    40: ("<pre>int f();\n  x</pre>", "exact", ""),
    41: (
        '<pre>Before<img src="diagram.png" alt="state machine">After</pre>',
        "lossy",
        "image in preformatted text",
    ),
    42: (
        '<pre>see <a href="https://example.test/spec">spec</a> here</pre>',
        "lossy",
        "link in preformatted text",
    ),
}


def test_markup_inside_pre_is_lossy_and_keeps_fallback_text(tmp_path: Path) -> None:
    items = {1: wi(1, "Epic", "EPIC-OS"), 2: wi(2, "Feature", "FEAT-A")}
    links = [("parent", 2, 1)]
    for ado_id, (html, _, _) in PRE_CASES.items():
        items[ado_id] = wi(ado_id, "Requirement", f"SRS-P-{ado_id}", **{"System.Description": html})
        links.append(("parent", ado_id, 2))
    link_all(items, links)
    out, registry = export(tmp_path, capture(tmp_path, list(PRE_CASES), items))
    ids = {b.ado_id: b.uid for b in registry.bindings.values()}
    lines = (out / "fields.tsv").read_text().splitlines()
    header = lines[0].split("\t")
    rows = {
        (r["uid"], r["field"]): r
        for r in (dict(zip(header, x.split("\t"), strict=True)) for x in lines[1:])
    }
    for ado_id, (_, fidelity, reason) in PRE_CASES.items():
        row = rows[(ids[ado_id], "Description")]
        assert row["fidelity"] == fidelity
        assert reason in row["reasons"]
    feature = out / "open/spec/features/FEAT-A"
    assert "Before[image: state machine]After" in (feature / "SRS-P-41.md").read_text()
    assert "see spec <https://example.test/spec> here" in (feature / "SRS-P-42.md").read_text()
