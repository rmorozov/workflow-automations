"""cycle-time reads the execution view that ``backlog-sync execution`` writes (CT-014)."""

from __future__ import annotations

import hashlib
import itertools
import json
from pathlib import Path

import pytest
import yaml

from workflow_automations.ado_common.snapshot import RawSnapshot, save_snapshot
from workflow_automations.backlog_sync.capture import load_manifest, run_resolve
from workflow_automations.backlog_sync.cli import main as bs_main
from workflow_automations.backlog_sync.identity import RegistryStore
from workflow_automations.cycle_time import execution_view, model
from workflow_automations.cycle_time.cli import main
from workflow_automations.cycle_time.spans import compute

COLLECTION = "https://ado.example/Coll"
PARENT = "System.LinkTypes.Hierarchy-Reverse"
CHILD = "System.LinkTypes.Hierarchy-Forward"
RELATED = "System.LinkTypes.Related"
AFFECTS = "Microsoft.VSTS.Common.Affects-Forward"
AFFECTED_BY = "Microsoft.VSTS.Common.Affects-Reverse"
ASSIGNEE = "Zelda Quirrel-Assignee"
GATE_POLICY = r"""
version: 4
disclosure:
  defaults:
    - {area: 'Platform\IPC', tier: open}
    - {area: 'Platform\Closed', tier: restricted}
aliases: [clients.yaml]
"""
CLIENTS = "table: clients\nversion: 1\nentries:\n  - {name: Acme Corp, alias: client-a}\n"
EXECUTION_POLICY = "fields:\n  criteria: Custom.Criteria\n"
CLOSED = {"System.AreaPath": "Platform\\Closed"}
NIGHTLY_SCENARIO = Path(__file__).parent / "scenarios" / "28_bug_verified_on_nightly.json"


def rel(name: str, target: int) -> dict:
    return {"rel": name, "url": f"{COLLECTION}/_apis/wit/workItems/{target}"}


def wi(ado_id: int, kind: str, number: str | None = None, rels=(), **fields) -> dict:
    f = {
        "System.Id": ado_id,
        "System.WorkItemType": kind,
        "System.Rev": 1,
        "System.Title": f"{kind} {ado_id}",
        "System.AreaPath": "Platform\\IPC",
        "System.State": "Active",
        "System.AssignedTo": {"displayName": ASSIGNEE, "uniqueName": "zq@example"},
        **fields,
    }
    if number:
        f["Custom.SpecNumber"] = number
    return {"id": ado_id, "fields": f, "relations": list(rels)}


def capture(folder: Path, snapshot_id: str, role: str, items: dict[int, dict], when: str) -> dict:
    snap = RawSnapshot(
        producer="test",
        source={"base_url": COLLECTION, "project": "Platform", "query_id": f"q-{snapshot_id}"},
        roots=sorted(items),
        items=list(items.values()),
        linked={},
        captured_at=when,
    )
    path = folder / f"{snapshot_id}.json"
    save_snapshot(snap, path, overwrite=True)
    return {
        "id": snapshot_id,
        "role": role,
        "query_id": f"q-{snapshot_id}",
        "file": path.name,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "captured_at": when,
    }


@pytest.fixture
def view(tmp_path: Path):
    """Epic 1 > Feature 2 (the BRQ) > SRS 3, SRS 4 and User Story 6 > SRS 7 (no Task);
    SRS 8 is in a restricted area. Task 140 relates to SRS 3 and 4; Bug 141 affects SRS 4;
    Bug 143 links nothing; Task 142 relates to SRS 8; Bug 144's title names a client;
    Bug 145 affects SRS 3, which does not report it back (unresolved).

    The work item IDs match the nightly scenario 28 (140-143) so its spans can be checked.
    """
    folder = tmp_path / "captures"
    folder.mkdir()
    spec = {
        1: wi(1, "Epic", number="EPIC-OS", rels=[rel(CHILD, 2)]),
        2: wi(2, "Feature", number="FEAT-IPC", rels=[rel(PARENT, 1)] + [
            rel(CHILD, c) for c in (3, 4, 6, 8, 140)
        ]),
        3: wi(3, "Requirement", number="SRS-IPC-0003", rels=[
            rel(PARENT, 2), rel(RELATED, 140), rel(RELATED, 144)
        ]),
        4: wi(4, "Requirement", number="SRS-IPC-0004", rels=[
            rel(PARENT, 2), rel(RELATED, 140), rel(AFFECTED_BY, 141)
        ]),
        6: wi(6, "User Story", number="US-IPC-6", rels=[rel(PARENT, 2), rel(CHILD, 7)]),
        7: wi(7, "Requirement", number="SRS-IPC-0007", rels=[rel(PARENT, 6)]),
        8: wi(8, "Requirement", number="SRS-IPC-0008", rels=[
            rel(PARENT, 2), rel(RELATED, 142)
        ], **CLOSED),
    }  # fmt: skip
    execution = {
        140: wi(
            140,
            "Task",
            rels=[rel(PARENT, 2), rel(RELATED, 3), rel(RELATED, 4)],
            **{"Custom.Criteria": "SRS-IPC-0003 AC-1; SRS-IPC-0004#AC-3, SRS-IPC-0003 AC-2"},
        ),
        141: wi(141, "Bug", rels=[rel(AFFECTS, 4)]),
        142: wi(142, "Task", rels=[rel(RELATED, 8)]),
        143: wi(143, "Bug"),
        144: wi(144, "Bug", rels=[rel(RELATED, 3)], **{"System.Title": "Crash at Acme Corp"}),
        145: wi(145, "Bug", rels=[rel(AFFECTS, 3)]),
    }
    entries = [
        capture(folder, "srs", "spec", spec, "2026-12-01T00:00:00+00:00"),
        capture(folder, "exec", "execution", execution, "2026-12-02T00:00:00+00:00"),
    ]
    manifest = folder / "capture.yaml"
    manifest.write_text(
        yaml.safe_dump(
            {
                "collection": COLLECTION,
                "project": "Platform",
                "number_field": "Custom.SpecNumber",
                "captures": entries,
            },
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    private = tmp_path / "private"
    counter = itertools.count(1)
    run_resolve(
        load_manifest(manifest),
        RegistryStore(private / "identity.tsv"),
        private / "run-1",
        mint=lambda: f"0193a5f2-7c1e-7000-8000-{next(counter):012x}",
    )
    (private / "policy.yaml").write_text(GATE_POLICY, encoding="utf-8")
    (private / "clients.yaml").write_text(CLIENTS, encoding="utf-8")
    (private / "execution.yaml").write_text(EXECUTION_POLICY, encoding="utf-8")
    out = private / "execution"
    code = bs_main(
        ["execution", "--capture", str(manifest), "--registry", str(private / "identity.tsv"),
         "--out", str(out), "--gate-policy", str(private / "policy.yaml"),
         "--policy", str(private / "execution.yaml")]
    )  # fmt: skip
    assert code in (0, 1)  # 1: ownerless unmapped items, which this test doesn't care about
    uid = {
        a: b.uid for (_, a), b in RegistryStore(private / "identity.tsv").load().bindings.items()
    }
    return out, uid


def item(wi_id: int, kind: str, title: str = "", tier: str = "open", linked: bool = False):
    """A closed work item in the shape of scenario 28."""
    return {
        "id": wi_id,
        "type": kind,
        "team": "Platform",
        "title": title or f"Synthetic {wi_id}",
        "tier": tier,
        "srs_linked": linked,
        "states": [
            {"rev": 1, "state": "Active", "at": "2026-11-02T09:00:00Z"},
            {"rev": 2, "state": "Resolved", "at": "2026-11-02T10:00:00Z"},
            {"rev": 3, "state": "Closed", "at": "2026-11-03T15:00:00Z"},
        ],
    }


def nightly_input(tmp_path: Path) -> Path:
    """Scenario 28 with every input flag inverted against the view, plus open-tier items
    the view restricts, leaves empty or doesn't hold at all."""
    raw = json.loads(NIGHTLY_SCENARIO.read_text(encoding="utf-8"))
    raw.pop("expected")
    for entry in raw["work_items"]:
        entry["srs_linked"] = entry["id"] == 143  # the view says the opposite
        entry["tier"] = "open"
    raw["work_items"] += [
        item(144, "Bug", "Crash at Acme Corp"),
        item(145, "Bug"),
        item(146, "Task", "Not in the view"),
    ]
    path = tmp_path / "input.json"
    path.write_text(json.dumps(raw), encoding="utf-8")
    return path


def test_view_is_read_back_with_links_criteria_parents_and_tiers(view) -> None:
    out, uid = view
    read = execution_view.read(out)
    assert read.collection == COLLECTION
    task = read.items[140]
    assert task.uid == uid[140] and task.type == "Task"
    assert task.srs == tuple(sorted((uid[3], uid[4])))  # both SRS kept
    assert task.criteria == {uid[3]: ("AC-1", "AC-2"), uid[4]: ("AC-3",)}
    assert task.planning_parent == uid[2]
    assert task.tier == "open"
    assert read.items[141].srs == (uid[4],)
    assert read.items[142].tier == "restricted"  # under a restricted SRS
    assert read.items[143].srs == () and not read.items[143].linked
    assert read.items[144].tier == ""  # a client name in the title: no tier
    assert read.items[145].srs == ()  # its only link is unresolved
    assert read.unresolved == 1


def test_every_srs_has_its_ado_id_brq_and_tier_even_without_a_task(view) -> None:
    out, uid = view
    srs = execution_view.read(out).srs
    assert set(srs) == {uid[3], uid[4], uid[7], uid[8]}
    lonely = srs[uid[7]]  # no Task links to it
    assert (lonely.ado_id, lonely.brq, lonely.parent_uid) == (7, uid[2], uid[6])
    assert (srs[uid[3]].brq, srs[uid[3]].tier) == (uid[2], "open")
    assert srs[uid[8]].tier == "restricted"


def test_linked_bug_gets_nightly_spans_and_unlinked_bug_keeps_close_lag(view, tmp_path) -> None:
    out, _ = view
    data = model.read(nightly_input(tmp_path))
    attached = execution_view.attach(data, execution_view.read(out))
    kinds = {r.item.id: [s.kind for s in r.spans] for r in compute(attached.data)}
    assert "nightly_wait" in kinds[141] and "verify_wait" not in kinds[141]  # closed first
    assert kinds[143][-1] == "close_lag"  # input said linked, the view says no SRS
    assert "nightly_wait" not in kinds[143]
    assert attached.unlinked == [143, 145, 146]  # counted, never dropped
    assert set(attached.data.work_items) == set(data.work_items)
    assert attached.unresolved == 1
    assert execution_view.notes(attached) == [
        "Platform: 3 of 7 work items without an SRS (43%), 2 of them Bugs",
        "Unresolved SRS links in the execution view: 1",
    ]


def test_with_view_a_title_shows_only_where_the_view_says_open(view, tmp_path, capsys) -> None:
    out, _ = view
    source = nightly_input(tmp_path)
    plain, with_view = tmp_path / "plain.json", tmp_path / "view.json"
    assert main(["trace", str(source), "-o", str(plain)]) == 0
    assert main(["trace", str(source), "--view", str(out), "-o", str(with_view)]) == 0
    before, after = plain.read_text(encoding="utf-8"), with_view.read_text(encoding="utf-8")
    for title in ("Synthetic 142", "Crash at Acme Corp", "Not in the view"):
        assert title in before  # the input says open
        assert title not in after  # restricted, empty, missing from the view
    assert "Synthetic 140" in after and "Synthetic 141" in after
    assert "without an SRS" in capsys.readouterr().err


def test_report_counts_unlinked_items_and_spans_stays_csv(view, tmp_path, capsys) -> None:
    out, _ = view
    source = nightly_input(tmp_path)
    assert main(["report", str(source), "--view", str(out)]) == 0
    printed = capsys.readouterr()
    assert "Platform: 3 of 7 work items without an SRS (43%), 2 of them Bugs" in printed.out
    assert main(["spans", str(source), "--view", str(out)]) == 0
    printed = capsys.readouterr()
    assert printed.out.splitlines()[0].startswith("wi_id,team,type,kind")
    assert "without an SRS" not in printed.out and "without an SRS" in printed.err


def test_assignee_reaches_no_object_output_or_error(view, tmp_path, capsys) -> None:
    out, _ = view
    assert ASSIGNEE in (out / "view.tsv").read_text(encoding="utf-8")  # the view has it
    read = execution_view.read(out)
    assert ASSIGNEE not in repr(read)
    source = nightly_input(tmp_path)
    attached = execution_view.attach(model.read(source), read)
    assert ASSIGNEE not in repr(attached)
    texts = []
    for command in (["spans"], ["report"], ["report", "--csv"]):
        assert main([*command, str(source), "--view", str(out)]) == 0
        texts.append(capsys.readouterr())
    trace = tmp_path / "t.json"
    assert main(["trace", str(source), "--view", str(out), "-o", str(trace)]) == 0
    texts.append(capsys.readouterr())
    # A broken row that holds the assignee: the error names the line, not the value.
    rows = (out / "view.tsv").read_text(encoding="utf-8").split("\n")
    rows[1] = rows[1].replace("\tTask\t", "\tTask\textra\t", 1)
    (out / "view.tsv").write_text("\n".join(rows), encoding="utf-8")
    assert main(["spans", str(source), "--view", str(out)]) == 2
    texts.append(capsys.readouterr())
    assert "view.tsv line 2" in texts[-1].err
    for captured in texts:
        assert ASSIGNEE not in captured.out + captured.err
    assert ASSIGNEE not in trace.read_text(encoding="utf-8")


def test_unknown_column_set_is_refused(view, tmp_path, capsys) -> None:
    out, _ = view
    text = (out / "view.tsv").read_text(encoding="utf-8")
    header, rest = text.split("\n", 1)
    (out / "view.tsv").write_text(header + "\tsalary\n" + rest.replace("\n", "\t\n"))
    with pytest.raises(execution_view.ViewError, match="1 unknown"):
        execution_view.read(out)
    assert main(["spans", str(nightly_input(tmp_path)), "--view", str(out)]) == 2
    assert "view.tsv: unexpected column set (1 unknown)" in capsys.readouterr().err


def test_headerless_file_never_echoes_its_cells(view, capsys) -> None:
    out, _ = view
    lines = (out / "view.tsv").read_text(encoding="utf-8").split("\n")
    (out / "view.tsv").write_text("\n".join(lines[1:]), encoding="utf-8")
    with pytest.raises(execution_view.ViewError, match="unknown") as caught:
        execution_view.read(out)
    assert ASSIGNEE not in str(caught.value)
    assert "Active" not in str(caught.value) and "Task" not in str(caught.value)


def test_missing_column_and_missing_manifest_are_refused(view) -> None:
    out, _ = view
    lines = (out / "spec_items.tsv").read_text(encoding="utf-8").splitlines()
    (out / "spec_items.tsv").write_text(
        "\n".join("\t".join(line.split("\t")[:-1]) for line in lines) + "\n"
    )
    with pytest.raises(execution_view.ViewError, match="missing tier"):
        execution_view.read(out)
    (out / "manifest.json").unlink()
    with pytest.raises(execution_view.ViewError, match="incomplete"):
        execution_view.read(out)


@pytest.mark.parametrize(
    "file, column, value, message",
    [
        ("view.tsv", "tier", "public", "tier must be"),
        ("view.tsv", "ado_id", "12a", "ado_id"),
        ("view.tsv", "ado_id", "0", "ado_id"),
        ("by_srs.tsv", "destination", "elsewhere", "destination"),
    ],
)
def test_bad_cells_are_refused_without_quoting_them(view, file, column, value, message) -> None:
    out, _ = view
    header, first, *rest = (out / file).read_text(encoding="utf-8").split("\n")
    cells = first.split("\t")
    cells[header.split("\t").index(column)] = value
    (out / file).write_text("\n".join([header, "\t".join(cells), *rest]), encoding="utf-8")
    with pytest.raises(execution_view.ViewError, match=message) as caught:
        execution_view.read(out)
    assert f" {value}" not in str(caught.value)
