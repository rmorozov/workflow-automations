"""Execution view and unmapped triage report on synthetic captures: BS-016 acceptance."""

from __future__ import annotations

import fnmatch
import hashlib
import itertools
import json
from pathlib import Path

import pytest
import yaml

from workflow_automations.ado_common.snapshot import RawSnapshot, save_snapshot
from workflow_automations.backlog_sync.capture import load_manifest, run_resolve
from workflow_automations.backlog_sync.cli import main
from workflow_automations.backlog_sync.execution import (
    VIEW_FILES,
    ExecutionError,
    OwnerRule,
    Policy,
    parse_policy,
    triage_owner,
)
from workflow_automations.backlog_sync.identity import RegistryStore

COLLECTION = "https://ado.example/Coll"
PARENT = "System.LinkTypes.Hierarchy-Reverse"
CHILD = "System.LinkTypes.Hierarchy-Forward"
RELATED = "System.LinkTypes.Related"
AFFECTS = "Microsoft.VSTS.Common.Affects-Forward"
AFFECTED_BY = "Microsoft.VSTS.Common.Affects-Reverse"

# The publisher's allowlist, literally as docs/specs/backlog-sync.md "Publication
# boundary" states it.
PUBLISHABLE = ("spec/**", "test-cases/**", "spec/elements/**", "products.yaml")

POLICY = """\
fields:
  product: Custom.Product
  build: Microsoft.VSTS.Build.FoundIn
  expected: Custom.ExpectedCriterion
  criteria: Custom.Criteria
  fixes: Custom.FixedInReleases
triage:
  field: Custom.TriageOwner
  owners:
    - area: Platform\\IPC
      owner: team-ipc
    - area: Platform\\IPC\\Ports
      owner: team-ports
"""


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


def spec_items() -> dict[int, dict]:
    """Epic 1 > Feature 2 > SRS 3, SRS 4. Task 5 is a child of SRS 3; Task 10 (planned
    under Feature 2) is related to both SRS; Bug 21 affects SRS 4."""
    return {
        1: wi(1, "Epic", number="EPIC-OS", rels=[rel(CHILD, 2)]),
        2: wi(
            2,
            "Feature",
            number="FEAT-IPC",
            rels=[rel(PARENT, 1), rel(CHILD, 3), rel(CHILD, 4), rel(CHILD, 10)],
        ),
        3: wi(
            3,
            "Requirement",
            number="SRS-IPC-0001",
            rels=[rel(PARENT, 2), rel(CHILD, 5), rel(RELATED, 10)],
        ),
        4: wi(
            4,
            "Requirement",
            number="SRS-IPC-0002",
            rels=[rel(PARENT, 2), rel(RELATED, 10), rel(AFFECTED_BY, 21)],
        ),
        5: wi(5, "Task", rels=[rel(PARENT, 3)], **{"System.State": "Active"}),
    }


def execution_items(task_state: str = "Active", task_rev: int = 1) -> dict[int, dict]:
    return {
        10: wi(
            10,
            "Task",
            rev=task_rev,
            rels=[rel(PARENT, 2), rel(RELATED, 3), rel(RELATED, 4)],
            **{
                "System.State": task_state,
                "System.AssignedTo": {"displayName": "Dev One", "uniqueName": "dev1@example"},
                "System.IterationPath": "Platform\\Sprint 12",
                "Custom.Criteria": "SRS-IPC-0001 AC-1; SRS-IPC-0002#AC-3, SRS-IPC-0001 AC-2",
            },
        ),
        # Disconnected: reached only as an execution root, release iteration, no SRS link.
        20: wi(
            20,
            "Bug",
            **{
                "System.State": "New",
                "System.AreaPath": "Platform\\IPC\\Ports\\Queue",
                "System.IterationPath": "Platform\\Release 5.3",
            },
        ),
        21: wi(
            21,
            "Bug",
            rels=[rel(AFFECTS, 4)],
            **{
                "System.State": "Active",
                "System.IterationPath": "Platform\\Release 5.3",
                "Custom.Product": "os-a 5.3",
                "Microsoft.VSTS.Build.FoundIn": "5.3.1-rc2",
                "Custom.ExpectedCriterion": "SRS-IPC-0002 AC-2",
                "Custom.FixedInReleases": "os-a 5.4=5.4.0; os-a 5.3=5.3.2",
            },
        ),
    }


def write_capture(
    folder: Path,
    cid: str,
    role: str,
    roots: list[int],
    items: list[dict],
    when: str,
    linked: dict[int, dict] | None = None,
) -> dict:
    snap = RawSnapshot(
        producer="test",
        source={"base_url": COLLECTION, "project": "Platform", "query_id": f"q-{cid}"},
        roots=roots,
        items=items,
        linked=linked or {},
        captured_at=when,
    )
    path = folder / f"{cid}.json"
    save_snapshot(snap, path, overwrite=True)
    return {
        "id": cid,
        "role": role,
        "query_id": f"q-{cid}",
        "file": path.name,
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "captured_at": when,
    }


def capture_set(folder: Path, exec_items: dict[int, dict] | None = None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    spec = spec_items()
    exec_items = execution_items() if exec_items is None else exec_items
    entries = [
        write_capture(
            folder, "srs", "spec", [3, 4], list(spec.values()), "2026-12-01T00:00:00+00:00"
        ),
        write_capture(
            folder,
            "release-bugs",
            "execution",
            sorted(exec_items),
            list(exec_items.values()),
            "2026-12-02T00:00:00+00:00",
        ),
    ]
    doc = {
        "collection": COLLECTION,
        "project": "Platform",
        "number_field": "Custom.SpecNumber",
        "number_prefixes": {"Requirement": "SRS-NEW"},
        "captures": entries,
    }
    path = folder / "capture.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


def counter_mint():
    counter = itertools.count(1)
    return lambda: f"0193a5f2-7c1e-7000-8000-{next(counter):012x}"


def resolve(capture: Path, registry: Path, out: Path) -> None:
    run_resolve(load_manifest(capture), RegistryStore(registry), out, mint=counter_mint())


def read_tsv(path: Path) -> list[dict[str, str]]:
    header, *rows = path.read_text(encoding="utf-8").splitlines()
    names = header.split("\t")
    return [dict(zip(names, row.split("\t"), strict=True)) for row in rows]


@pytest.fixture
def run(tmp_path: Path):
    """Resolve the capture set, then build the view with the literal POLICY."""
    capture = capture_set(tmp_path / "captures")
    private = tmp_path / "backlog-sync-private"
    resolve(capture, private / "identity.tsv", private / "run-1")
    (private / "execution.yaml").write_text(POLICY, encoding="utf-8")
    code = main(
        [
            "execution",
            "--capture",
            str(capture),
            "--registry",
            str(private / "identity.tsv"),
            "--policy",
            str(private / "execution.yaml"),
            "--out",
            str(private / "execution"),
        ]
    )
    uids = {
        ado: b.uid
        for (_, ado), b in RegistryStore(private / "identity.tsv").load().bindings.items()
    }
    return code, private, uids


def test_task_linked_to_two_srs_appears_under_both(run) -> None:
    code, private, uid = run
    assert code == 0
    under = [r for r in read_tsv(private / "execution/by_srs.tsv") if r["item_uid"] == uid[10]]
    assert [(r["srs_number"], r["kind"], r["criteria"], r["destination"]) for r in under] == [
        ("SRS-IPC-0001", "related", "AC-1,AC-2", "execution"),
        ("SRS-IPC-0002", "related", "AC-3", "execution"),
    ]
    [task] = [r for r in read_tsv(private / "execution/view.tsv") if r["uid"] == uid[10]]
    assert task["status"] == "mapped"
    assert task["srs"] == ",".join(sorted([uid[3], uid[4]]))
    assert task["planning_parent"] == uid[2]  # the Feature, not an SRS
    assert (task["state"], task["assignee"], task["iteration"]) == (
        "Active",
        "Dev One",
        "Platform\\Sprint 12",
    )
    assert task["triage_owner"] == "" and task["notes"] == ""


def test_disconnected_bug_in_release_iteration_is_unmapped_with_its_owner(run) -> None:
    _, private, uid = run
    [bug] = [r for r in read_tsv(private / "execution/view.tsv") if r["uid"] == uid[20]]
    # A release iteration alone does not identify a requirement.
    assert (bug["status"], bug["iteration"], bug["srs"]) == (
        "unmapped",
        "Platform\\Release 5.3",
        "",
    )
    assert bug["triage_owner"] == "team-ports"  # the longest area rule wins
    report = read_tsv(private / "execution/unmapped.tsv")
    assert [(r["uid"], r["status"], r["triage_owner"], r["owner_source"]) for r in report] == [
        (uid[20], "unmapped", "team-ports", "area")
    ]
    assert report[0]["title"] == "Bug 20"


def test_bug_records_product_build_expected_criterion_and_fixes(run) -> None:
    _, private, uid = run
    [bug] = [r for r in read_tsv(private / "execution/view.tsv") if r["uid"] == uid[21]]
    assert bug["status"] == "mapped" and bug["srs"] == uid[4]
    assert (bug["product"], bug["build"]) == ("os-a 5.3", "5.3.1-rc2")
    assert bug["expected"] == f"{uid[4]}#AC-2"
    assert bug["fixes"] == "os-a 5.3=5.3.2; os-a 5.4=5.4.0"  # one entry per release, sorted
    [link] = [r for r in read_tsv(private / "execution/links.tsv") if r["item_uid"] == uid[21]]
    assert (link["kind"], link["direction"], link["other_number"]) == (
        "affects",
        "out",
        "SRS-IPC-0002",
    )


def test_srs_child_task_leaves_no_file_or_link_in_either_tree(tmp_path: Path) -> None:
    capture = capture_set(tmp_path / "captures")
    trees = {}
    for name in ("system-model", "system-model-restricted"):
        (tmp_path / name / "spec").mkdir(parents=True)
        (tmp_path / name / "spec/readme.md").write_text("tree\n", encoding="utf-8")
        trees[name] = tmp_path / name
    before = {p: p.read_bytes() for t in trees.values() for p in t.rglob("*") if p.is_file()}
    private = tmp_path / "backlog-sync-private"
    resolve(capture, private / "identity.tsv", private / "run-1")
    (private / "execution.yaml").write_text(POLICY, encoding="utf-8")
    code = main(
        ["execution", "--capture", str(capture), "--registry", str(private / "identity.tsv"),
         "--policy", str(private / "execution.yaml"), "--out", str(private / "execution")]
    )  # fmt: skip
    assert code == 0
    after = {p: p.read_bytes() for t in trees.values() for p in t.rglob("*") if p.is_file()}
    assert after == before
    uid = {
        a: b.uid for (_, a), b in RegistryStore(private / "identity.tsv").load().bindings.items()
    }
    coverage = (private / "run-1/coverage.tsv").read_text(encoding="utf-8")
    assert f"edge\tparent:{uid[5]}:{uid[3]}\texecution\tagreed" in coverage.splitlines()
    [task] = [r for r in read_tsv(private / "execution/view.tsv") if r["uid"] == uid[5]]
    assert (task["status"], task["planning_parent"], task["srs"]) == ("mapped", uid[3], uid[3])

    # The view itself refuses to go into a tree.
    for target in (trees["system-model"] / "execution", trees["system-model"] / "spec/x"):
        code = main(
            ["execution", "--capture", str(capture), "--registry", str(private / "identity.tsv"),
             "--out", str(target)]
        )  # fmt: skip
        assert code == 3 and not target.exists()


def test_board_update_changes_only_the_view(tmp_path: Path) -> None:
    private = tmp_path / "backlog-sync-private"
    for step, (state, rev) in enumerate((("Active", 1), ("Closed", 2)), start=1):
        capture = capture_set(tmp_path / f"captures-{step}", execution_items(state, rev))
        resolve(capture, private / "identity.tsv", private / f"run-{step}")
        (private / "execution.yaml").write_text(POLICY, encoding="utf-8")
        assert main(
            ["execution", "--capture", str(capture), "--registry", str(private / "identity.tsv"),
             "--policy", str(private / "execution.yaml"),
             "--out", str(private / f"execution-{step}")]
        ) == 0  # fmt: skip
    one, two = private / "run-1", private / "run-2"
    # Coverage (what item trees and check depend on) is unchanged by a state change.
    assert (one / "coverage.tsv").read_bytes() == (two / "coverage.tsv").read_bytes()
    view1 = read_tsv(private / "execution-1/view.tsv")
    view2 = read_tsv(private / "execution-2/view.tsv")
    changed = [
        (a["ado_id"], k, a[k], b[k])
        for a, b in zip(view1, view2, strict=True)
        for k in a
        if a[k] != b[k]
    ]
    assert changed == [("10", "state", "Active", "Closed"), ("10", "rev", "1", "2")]
    for name in ("by_srs.tsv", "links.tsv", "unmapped.tsv"):
        a = (private / "execution-1" / name).read_text(encoding="utf-8")
        b = (private / "execution-2" / name).read_text(encoding="utf-8")
        assert a.replace("\tActive\t", "\tClosed\t") == b.replace("\tActive\t", "\tClosed\t")


def test_publisher_allowlist_excludes_every_view_file(run) -> None:
    _, private, _ = run
    written = sorted(p.name for p in (private / "execution").iterdir())
    assert written == sorted(VIEW_FILES)
    for name in written:
        for rel_path in (name, f"execution/{name}"):
            assert not any(fnmatch.fnmatch(rel_path, g) for g in PUBLISHABLE), rel_path
    exposed = json.loads((private / "execution/manifest.json").read_text(encoding="utf-8"))
    assert exposed["registry_version"] == 1
    assert exposed["counts"] == {"mapped": 3, "unmapped": 1}


def test_ownerless_unmapped_item_exits_1_and_disagreeing_link_is_unresolved(
    tmp_path: Path, capsys
) -> None:
    items = execution_items()
    items[30] = wi(30, "Bug", **{"System.AreaPath": "Other\\Area"})  # no rule matches
    items[31] = wi(31, "Bug", rels=[rel(AFFECTS, 3)])  # SRS 3 does not report it
    capture = capture_set(tmp_path / "captures", items)
    private = tmp_path / "private"
    resolve(capture, private / "identity.tsv", private / "run-1")
    (private / "execution.yaml").write_text(POLICY, encoding="utf-8")
    code = main(
        ["execution", "--capture", str(capture), "--registry", str(private / "identity.tsv"),
         "--policy", str(private / "execution.yaml"), "--out", str(private / "execution")]
    )  # fmt: skip
    assert code == 1
    uid = {
        a: b.uid for (_, a), b in RegistryStore(private / "identity.tsv").load().bindings.items()
    }
    assert f"no triage owner: {uid[30]} (#30, unmapped)" in capsys.readouterr().out
    report = {r["ado_id"]: r for r in read_tsv(private / "execution/unmapped.tsv")}
    assert (report["30"]["owner_source"], report["30"]["triage_owner"]) == ("none", "")
    assert (report["31"]["status"], report["31"]["triage_owner"]) == ("unresolved", "team-ipc")


def test_unbound_items_fail_before_writing(tmp_path: Path, capsys) -> None:
    capture = capture_set(tmp_path / "captures")
    private = tmp_path / "private"
    resolve(capture, private / "identity.tsv", private / "run-1")
    items = execution_items()
    items[40] = wi(40, "Bug")
    newer = capture_set(tmp_path / "captures-2", items)
    code = main(
        ["execution", "--capture", str(newer), "--registry", str(private / "identity.tsv"),
         "--out", str(private / "execution")]
    )  # fmt: skip
    assert code == 3 and not (private / "execution").exists()
    assert "#40" in capsys.readouterr().err
    assert main(
        ["execution", "--capture", str(newer), "--registry", str(private / "missing.tsv"),
         "--out", str(private / "execution")]
    ) == 3  # fmt: skip


def test_out_must_be_empty(run) -> None:
    _, private, _ = run
    capture = private.parent / "captures/capture.yaml"
    code = main(
        ["execution", "--capture", str(capture), "--registry", str(private / "identity.tsv"),
         "--out", str(private / "execution")]
    )  # fmt: skip
    assert code == 3


def test_criterion_references_that_do_not_resolve_are_noted(tmp_path: Path) -> None:
    items = execution_items()
    items[10]["fields"]["Custom.Criteria"] = (
        "SRS-IPC-0001 AC-1; SRS-IPC-9999 AC-1; AC-4; EPIC-OS AC-1"
    )
    items[21]["fields"]["Custom.ExpectedCriterion"] = "SRS-IPC-0001#AC-1"  # not linked
    capture = capture_set(tmp_path / "captures", items)
    private = tmp_path / "private"
    resolve(capture, private / "identity.tsv", private / "run-1")
    (private / "execution.yaml").write_text(POLICY, encoding="utf-8")
    assert main(
        ["execution", "--capture", str(capture), "--registry", str(private / "identity.tsv"),
         "--policy", str(private / "execution.yaml"), "--out", str(private / "execution")]
    ) == 0  # fmt: skip
    uid = {
        a: b.uid for (_, a), b in RegistryStore(private / "identity.tsv").load().bindings.items()
    }
    view = {r["ado_id"]: r for r in read_tsv(private / "execution/view.tsv")}
    assert view["10"]["notes"] == (
        "criterion names unknown SRS SRS-IPC-9999; "
        "criterion 'AC-4' is not `<SRS number> AC-<n>`; "
        "criterion EPIC-OS AC-1 names an SRS that is not linked"
    )
    by_srs = [r for r in read_tsv(private / "execution/by_srs.tsv") if r["item_uid"] == uid[10]]
    assert [r["criteria"] for r in by_srs] == ["AC-1", ""]
    assert view["21"]["expected"] == f"{uid[3]}#AC-1"
    assert view["21"]["notes"] == "expected criterion's SRS is not linked"


def run_view(capture: Path, private: Path, out: Path) -> int:
    (private / "execution.yaml").write_text(POLICY, encoding="utf-8")
    return main(
        ["execution", "--capture", str(capture), "--registry", str(private / "identity.tsv"),
         "--policy", str(private / "execution.yaml"), "--out", str(out)]
    )  # fmt: skip


def tree_files(tree: Path) -> list[str]:
    return sorted(str(p.relative_to(tree)) for p in tree.rglob("*"))


@pytest.mark.parametrize("dangling", [False, True])
def test_alias_into_a_tree_is_refused_on_the_physical_path(tmp_path: Path, dangling) -> None:
    """Review of e9d6071 (P1): an alias outside the tree pointing into it."""
    capture = capture_set(tmp_path / "captures")
    private = tmp_path / "backlog-sync-private"
    resolve(capture, private / "identity.tsv", private / "run-1")
    tree = tmp_path / "tree"
    (tree / "spec/features").mkdir(parents=True)
    before = tree_files(tree)
    alias = tmp_path / "alias"
    if dangling:  # the alias itself is the --out and points at a missing directory
        alias.symlink_to(tree / "spec/features/private")
        out = alias
    else:
        alias.symlink_to(tree / "spec/features", target_is_directory=True)
        out = alias / "private"
    assert run_view(capture, private, out) == 3
    assert tree_files(tree) == before  # nothing staged or written in the tree
    assert not list(tmp_path.glob(".private.staging-*"))


def test_alias_to_a_private_directory_is_written_there(tmp_path: Path) -> None:
    capture = capture_set(tmp_path / "captures")
    private = tmp_path / "backlog-sync-private"
    resolve(capture, private / "identity.tsv", private / "run-1")
    (tmp_path / "link").symlink_to(private, target_is_directory=True)
    assert run_view(capture, private, tmp_path / "link/execution") == 0
    assert sorted(p.name for p in (private / "execution").iterdir()) == sorted(VIEW_FILES)


@pytest.mark.parametrize("brk", ["\r\n", "\r", "\n", "\u2028", "\x0b", "\x85"])
def test_line_boundaries_in_cells_never_split_a_row(tmp_path: Path, brk: str) -> None:
    """Review of e9d6071 (P2): CRLF and bare CR in a title and a configured text field."""
    items = execution_items()
    items[20]["fields"]["System.Title"] = f"hello{brk}there"
    items[21]["fields"]["Custom.Product"] = f"os-a{brk}5.3\t(rc)"
    capture = capture_set(tmp_path / "captures", items)
    private = tmp_path / "private"
    resolve(capture, private / "identity.tsv", private / "run-1")
    assert run_view(capture, private, private / "execution") == 0
    for name in ("view.tsv", "by_srs.tsv", "links.tsv", "unmapped.tsv"):
        raw = (private / "execution" / name).read_bytes().decode("utf-8")
        lines = raw.split("\n")
        assert lines[-1] == "" and all(line == line.rstrip("\r") for line in lines), name
        width = lines[0].count("\t")
        assert all(line.count("\t") == width for line in lines[:-1]), name
        assert len(raw.splitlines()) == len(lines) - 1, name  # no hidden boundary anywhere
    view = {r["ado_id"]: r for r in read_tsv(private / "execution/view.tsv")}
    assert view["21"]["product"] == "os-a 5.3 (rc)"
    [bug] = read_tsv(private / "execution/unmapped.tsv")
    assert bug["title"] == "hello there"


# --- policy parser: literal YAML ---------------------------------------------------------


def test_policy_literal_full() -> None:
    policy = parse_policy(POLICY)
    assert policy == Policy(
        product_field="Custom.Product",
        build_field="Microsoft.VSTS.Build.FoundIn",
        expected_field="Custom.ExpectedCriterion",
        criteria_field="Custom.Criteria",
        fixes_field="Custom.FixedInReleases",
        owner_field="Custom.TriageOwner",
        owner_rules=(
            OwnerRule("Platform\\IPC", "team-ipc"),
            OwnerRule("Platform\\IPC\\Ports", "team-ports"),
        ),
        default_owner=None,
    )


def test_policy_empty_file_and_null_build() -> None:
    assert parse_policy("") == Policy()
    assert parse_policy("# nothing here\n") == Policy()
    policy = parse_policy("fields:\n  build: null\ntriage:\n  default: platform-triage\n")
    assert policy.build_field is None and policy.default_owner == "platform-triage"


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("- just\n- a list\n", "not a mapping"),
        ("fields: {}\nowners: []\n", "unknown key\\(s\\) owners"),
        (
            "fields:\n  found_in: Microsoft.VSTS.Build.FoundIn\n",
            "unknown field key\\(s\\) found_in",
        ),
        ("fields:\n  product: ' Custom.Product'\n", "fields.product"),
        ("fields:\n  product: 7\n", "fields.product"),
        ("triage:\n  owner: team-ipc\n", "unknown triage key\\(s\\) owner"),
        ("triage:\n  default: ''\n", "triage.default"),
        ("triage:\n  owners:\n    area: Platform\n", "must be a list"),
        ("triage:\n  owners:\n    - area: Platform\n", "exactly `area` and `owner`"),
        (
            "triage:\n  owners:\n    - area: Platform\n      owner: a\n      team: b\n",
            "exactly `area` and `owner`",
        ),
        ("triage:\n  owners:\n    - area: '\\'\n      owner: a\n", "non-empty area path"),
        ("triage:\n  owners:\n    - area: Platform\n      owner: '  '\n", "non-empty owner"),
        (
            "triage:\n  owners:\n"
            "    - area: Platform\\IPC\n      owner: a\n"
            "    - area: platform\\ipc\\\n      owner: b\n",
            "two owner rules",
        ),
        ("fields: [\n", "not YAML"),
    ],
)
def test_policy_literal_errors(text: str, message: str) -> None:
    with pytest.raises(ExecutionError, match=message):
        parse_policy(text)


def test_owner_rules_match_whole_segments_case_insensitively() -> None:
    policy = parse_policy(POLICY + "  default: platform-triage\n")
    cases = {
        "Platform\\IPC": ("team-ipc", "area"),
        "platform\\ipc\\Ports": ("team-ports", "area"),
        "Platform\\IPC\\Ports\\Queue": ("team-ports", "area"),
        "Platform\\IPCX": ("platform-triage", "default"),
        "Platform": ("platform-triage", "default"),
    }
    for area, expected in cases.items():
        assert triage_owner(policy, {"System.AreaPath": area}) == expected, area
    # The triage field wins over area rules; a blank field falls back to them.
    fields = {"System.AreaPath": "Platform\\IPC", "Custom.TriageOwner": "lead-x"}
    assert triage_owner(policy, fields) == ("lead-x", "field")
    fields["Custom.TriageOwner"] = "  "
    assert triage_owner(policy, fields) == ("team-ipc", "area")
    assert triage_owner(Policy(), {"System.AreaPath": "Platform"}) == ("", "none")


# --- spec items and tiers (BS-022) -------------------------------------------------------

GATE_POLICY = r"""
version: 4
disclosure:
  tags: {open: 'disclosure:open', restricted: 'disclosure:restricted'}
  defaults:
    - {area: 'Platform\IPC', tier: open}
    - {area: 'Platform\Closed', tier: restricted}
scanner:
  review:
    - {id: codename, pattern: '\bbluebird\b', ignore_case: true}
aliases: [clients.yaml]
"""
CLIENTS = "table: clients\nversion: 1\nentries:\n  - {name: Acme Corp, alias: client-a}\n"
CLOSED = {"System.AreaPath": "Platform\\Closed"}


def tiered_capture(folder: Path) -> Path:
    """Epic 1 > Feature 2 > SRS 3 (open), SRS 8 (restricted area), User Story 6 > SRS 7
    (no Task), and SRS 12-14 whose Disclosure field or tags override the area. Task 10 is
    related to SRS 3, Task 11 (open area) to SRS 8, Task 15 (restricted area) to SRS 3;
    Bugs 21 and 23-26 have titles the gate's rules match; Bug 22 affects SRS 99, which no
    capture holds in full."""
    titled = {
        21: "Crash at Acme Corp",
        23: "Bluebird port leak",
        24: "Lab box 10.20.30.40 is down",
        25: "Acme&nbsp;Corp hang",
        26: "Implement SRS-ACME-CORP-1",
    }
    folder.mkdir(parents=True, exist_ok=True)
    spec = {
        1: wi(1, "Epic", number="EPIC-OS", rels=[rel(CHILD, 2)]),
        2: wi(
            2,
            "Feature",
            number="FEAT-IPC",
            rels=[rel(PARENT, 1)] + [rel(CHILD, c) for c in (3, 6, 8, 12, 13, 14)],
        ),
        3: wi(
            3,
            "Requirement",
            number="SRS-IPC-0001",
            rels=[rel(PARENT, 2)] + [rel(RELATED, r) for r in (10, 15, *titled)],
        ),
        12: wi(
            12,
            "Requirement",
            number="SRS-IPC-0012",
            rels=[rel(PARENT, 2)],
            **{"Custom.Disclosure": "Restricted"},  # the field over an open area
        ),
        13: wi(
            13,
            "Requirement",
            number="SRS-IPC-0013",
            rels=[rel(PARENT, 2)],
            **{"System.Tags": "Disclosure:Open", **CLOSED},  # a tag over a closed area
        ),
        14: wi(
            14,
            "Requirement",
            number="SRS-IPC-0014",
            rels=[rel(PARENT, 2)],
            **{"System.Tags": "disclosure:open; disclosure:restricted"},
        ),
        6: wi(6, "User Story", number="US-IPC-1", rels=[rel(PARENT, 2), rel(CHILD, 7)]),
        7: wi(7, "Requirement", number="SRS-IPC-0007", rels=[rel(PARENT, 6)]),
        8: wi(
            8,
            "Requirement",
            number="SRS-IPC-0008",
            rels=[rel(PARENT, 2), rel(RELATED, 11)],
            **CLOSED,
        ),
    }
    execution = {
        10: wi(10, "Task", rels=[rel(RELATED, 3)]),
        11: wi(11, "Task", rels=[rel(RELATED, 8)]),
        15: wi(15, "Task", rels=[rel(RELATED, 3)], **CLOSED),
        22: wi(22, "Bug", rels=[rel(AFFECTS, 99)]),
        **{
            n: wi(n, "Bug", rels=[rel(RELATED, 3)], **{"System.Title": title})
            for n, title in titled.items()
        },
    }
    entries = [
        write_capture(
            folder,
            "srs",
            "spec",
            [3, 7, 8, 12, 13, 14],
            list(spec.values()),
            "2026-12-01T00:00:00+00:00",
        ),
        write_capture(
            folder, "exec", "execution", sorted(execution), list(execution.values()),
            "2026-12-02T00:00:00+00:00",
            linked={99: {"System.WorkItemType": "Requirement", "Custom.SpecNumber": "SRS-X-0099"}},
        ),
    ]  # fmt: skip
    doc = {
        "collection": COLLECTION,
        "project": "Platform",
        "number_field": "Custom.SpecNumber",
        "captures": entries,
    }
    path = folder / "capture.yaml"
    path.write_text(yaml.safe_dump(doc, sort_keys=False), encoding="utf-8")
    return path


@pytest.fixture
def tiered(tmp_path: Path):
    capture = tiered_capture(tmp_path / "captures")
    private = tmp_path / "private"
    resolve(capture, private / "identity.tsv", private / "run-1")
    (private / "policy.yaml").write_text(GATE_POLICY, encoding="utf-8")
    (private / "clients.yaml").write_text(CLIENTS, encoding="utf-8")

    def view(out: str, *extra: str) -> int:
        return main(
            ["execution", "--capture", str(capture), "--registry",
             str(private / "identity.tsv"), "--out", str(private / out), *extra]
        )  # fmt: skip

    assert view("with-tiers", "--gate-policy", str(private / "policy.yaml")) == 0
    uid = {
        a: b.uid for (_, a), b in RegistryStore(private / "identity.tsv").load().bindings.items()
    }
    return capture, private, uid, view


def test_spec_items_cover_every_srs_with_parent_and_feature(tiered) -> None:
    _, private, uid, _ = tiered
    rows = {r["ado_id"]: r for r in read_tsv(private / "with-tiers/spec_items.tsv")}
    assert sorted(rows, key=int) == ["2", "3", "6", "7", "8", "12", "13", "14"]  # no Epic
    srs7 = rows["7"]  # no Task links to it
    assert (srs7["uid"], srs7["number"], srs7["type"]) == (uid[7], "SRS-IPC-0007", "Requirement")
    assert (srs7["parent_uid"], srs7["feature_uid"]) == (uid[6], uid[2])  # through the story
    assert (rows["3"]["parent_uid"], rows["3"]["feature_uid"]) == (uid[2], uid[2])
    assert (rows["6"]["parent_uid"], rows["6"]["feature_uid"]) == (uid[2], uid[2])
    assert (rows["2"]["parent_uid"], rows["2"]["feature_uid"]) == (uid[1], "")
    assert rows["8"]["area"] == "Platform\\Closed"
    assert {a: r["tier"] for a, r in rows.items()} == {
        "2": "open",
        "3": "open",
        "6": "open",
        "7": "open",
        "8": "restricted",
        "12": "restricted",  # the field wins over the area
        "13": "open",  # a tag wins over the area
        "14": "restricted",  # both tags
    }


def test_spec_item_tiers_equal_the_export_tiers(tiered) -> None:
    capture, private, uid, _ = tiered
    code = main(
        ["export", "--capture", str(capture), "--registry", str(private / "identity.tsv"),
         "--out", str(private / "export"), "--policy", str(private / "policy.yaml")]
    )  # fmt: skip
    assert code == 0
    exported: dict[str, str] = {}
    for path in (private / "export").rglob("*.md"):
        meta = yaml.safe_load(path.read_text(encoding="utf-8").split("---\n")[1])
        if "stub" not in meta:
            exported[meta["uid"]] = meta["tier"]
    rows = read_tsv(private / "with-tiers/spec_items.tsv")
    assert {r["uid"] for r in rows} <= set(exported)
    for row in rows:
        assert row["tier"] == exported[row["uid"]], row["number"]


def test_execution_tiers_take_the_stricter_srs_and_clear_titles(tiered) -> None:
    _, private, uid, _ = tiered
    view = {r["ado_id"]: r for r in read_tsv(private / "with-tiers/view.tsv")}
    assert view["10"]["tier"] == "open"
    assert view["11"]["tier"] == "restricted"  # an open Task under a restricted SRS
    assert view["21"]["tier"] == ""  # client name in the title: never cleared
    assert view["21"]["notes"] == "tier empty: title matches alias-name"
    assert view["22"]["tier"] == "restricted"  # its SRS is outside the captures
    assert view["22"]["notes"] == "tier restricted: linked SRS #99 is not captured"
    assert view["15"]["tier"] == "restricted"  # its own area, under an open SRS
    for ado_id, rule in (
        ("23", "codename"),
        ("24", "ipv4"),
        ("25", "alias-name"),
        ("26", "alias-name-in-number"),
    ):
        assert view[ado_id]["tier"] == "", ado_id
        assert view[ado_id]["notes"] == f"tier empty: title matches {rule}"


def test_without_gate_policy_tiers_are_empty_and_the_rest_unchanged(tiered) -> None:
    _, private, _, view = tiered
    assert view("plain") == 0
    plain, tiers = private / "plain", private / "with-tiers"
    for name in ("by_srs.tsv", "links.tsv", "unmapped.tsv"):
        assert (plain / name).read_bytes() == (tiers / name).read_bytes(), name
    old = [c for c in read_tsv(plain / "view.tsv")[0] if c not in ("notes", "tier")]
    for a, b in zip(read_tsv(plain / "view.tsv"), read_tsv(tiers / "view.tsv"), strict=True):
        assert [a[c] for c in old] == [b[c] for c in old]
        assert a["tier"] == "" and a["notes"] == ""
    spec_plain = read_tsv(plain / "spec_items.tsv")
    assert spec_plain and all(r["tier"] == "" for r in spec_plain)
    assert [{**r, "tier": ""} for r in read_tsv(tiers / "spec_items.tsv")] == spec_plain


def test_view_header_keeps_the_bs016_columns_first(run) -> None:
    _, private, _ = run
    header = (private / "execution/view.tsv").read_text().splitlines()[0].split("\t")
    assert header[-1] == "tier" and header[:-1][:2] == ["uid", "ado_id"]
    assert all(r["tier"] == "" for r in read_tsv(private / "execution/view.tsv"))


def test_spec_items_hold_no_title_and_are_not_publishable(tiered) -> None:
    _, private, _, _ = tiered
    text = (private / "with-tiers/spec_items.tsv").read_text(encoding="utf-8")
    assert text.splitlines()[0] == "uid\tado_id\tnumber\ttype\tparent_uid\tfeature_uid\tarea\ttier"
    for title in ("Feature 2", "User Story 6", "Requirement 3", "Requirement 7", "Requirement 8"):
        assert title not in text
    assert "spec_items.tsv" in VIEW_FILES
    assert not any(fnmatch.fnmatch("spec_items.tsv", g) for g in PUBLISHABLE)


def test_bad_gate_policy_writes_nothing(tiered, capsys) -> None:
    _, private, _, view = tiered
    (private / "bad.yaml").write_text("version: 1\ndisclosure: {fallback: secret}\n")
    assert view("bad", "--gate-policy", str(private / "bad.yaml")) == 3
    assert not (private / "bad").exists()
    assert "open or restricted" in capsys.readouterr().err
