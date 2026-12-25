"""The classification gate on synthetic captures: every BS-003 acceptance case."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest
import yaml

from workflow_automations.ado_common.snapshot import RawSnapshot, save_snapshot
from workflow_automations.backlog_sync.check import check_combined, check_open
from workflow_automations.backlog_sync.cli import main
from workflow_automations.backlog_sync.edges import REFERENCE_KINDS
from workflow_automations.backlog_sync.gate import GateError, load_decisions

COLLECTION = "https://ado.example/Coll"
REF_FOR: dict[str, list] = {}
for _ref, (_kind, _from) in REFERENCE_KINDS.items():
    REF_FOR.setdefault(_kind, [None, None])[0 if _from else 1] = _ref

POLICY = r"""
version: 1
scope:
  areas: ['Platform\IPC', 'Platform\Closed']
disclosure:
  defaults:
    - {area: 'Platform\IPC', tier: open}
    - {area: 'Platform\Closed', tier: restricted}
scanner:
  hard:
    - {id: internal-host, pattern: '\b[a-z0-9-]+\.corp\.example\b'}
    - {id: lab-url, pattern: 'https?://lab\.'}
  review:
    - {id: codename, pattern: '\bbluebird\b', ignore_case: true}
aliases: [clients.yaml]
"""
CLIENTS = """
table: platform-clients
version: 1
entries:
  - {name: Acme Corp, alias: client-a}
"""


def wi(ado_id: int, kind: str, number: str, rev: int = 1, **fields) -> dict:
    f = {
        "System.Id": ado_id,
        "System.WorkItemType": kind,
        "System.Rev": rev,
        "System.Title": f"{kind} {ado_id}",
        "System.AreaPath": "Platform\\IPC",
        "System.TeamProject": "Platform",
        "Custom.SpecNumber": number,
    }
    f.update(fields)
    return {"id": ado_id, "fields": f, "relations": []}


def link_all(items: dict[int, dict], links: list[tuple[str, int, int]]) -> None:
    for kind, a, b in links:
        from_ref, to_ref = REF_FOR[kind]
        if kind == "related":
            from_ref = to_ref = REF_FOR["related"][0]
        for owner, other, ref in ((a, b, from_ref), (b, a, to_ref)):
            if owner in items:
                url = f"{COLLECTION}/_apis/wit/workItems/{other}"
                items[owner]["relations"].append({"rel": ref, "url": url})


def capture(tmp: Path, items: dict[int, dict], roots: list[int]) -> Path:
    snap = RawSnapshot(
        producer="test",
        source={"base_url": COLLECTION, "project": "Platform", "query_id": "q"},
        roots=roots,
        items=list(items.values()),
        captured_at="2026-12-01T00:00:00+00:00",
    )
    path = tmp / "srs.json"
    save_snapshot(snap, path, overwrite=True)
    manifest = {
        "collection": COLLECTION,
        "project": "Platform",
        "number_field": "Custom.SpecNumber",
        "captures": [
            {
                "id": "srs",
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


def policy_file(tmp: Path, text: str = POLICY) -> Path:
    (tmp / "clients.yaml").write_text(CLIENTS, encoding="utf-8")
    path = tmp / "policy.yaml"
    path.write_text(text, encoding="utf-8")
    return path


def run(tmp: Path, manifest: Path, out: str, *extra: str) -> tuple[int, Path]:
    argv = [
        "export",
        "--capture",
        str(manifest),
        "--registry",
        str(tmp / "identity.tsv"),
        "--out",
        str(tmp / out),
        "--policy",
        str(tmp / "policy.yaml"),
        *extra,
    ]
    return main(argv), tmp / out


def tsv(path: Path) -> list[dict[str, str]]:
    lines = path.read_text(encoding="utf-8").splitlines()
    header = lines[0].split("\t")
    return [dict(zip(header, line.split("\t"), strict=True)) for line in lines[1:]]


def coverage(out: Path) -> dict[str, tuple[str, str]]:
    return {r["key"]: (r["disposition"], r["detail"]) for r in tsv(out / "coverage.tsv")}


def uids(tmp: Path) -> dict[int, str]:
    rows = [r for r in (tmp / "identity.tsv").read_text().splitlines() if not r.startswith("#")]
    header = rows[0].split("\t")
    table = [dict(zip(header, r.split("\t"), strict=True)) for r in rows[1:]]
    return {int(r["ado_id"]): r["uid"] for r in table}


def tree_text(root: Path) -> str:
    return "\n".join(p.read_text(encoding="utf-8") for p in sorted(root.rglob("*.md")))


def assert_checks_pass(out: Path) -> None:
    assert check_open(out / "open") == []
    assert check_combined(out / "open", out / "restricted", out / "coverage.tsv") == []


# --- one capture with every case ---------------------------------------------------------

CLOSED = {"System.AreaPath": "Platform\\Closed"}


def gate_items() -> tuple[dict[int, dict], list[int]]:
    items = {
        1: wi(1, "Epic", "EPIC-OS"),
        2: wi(2, "Feature", "FEAT-A"),
        3: wi(3, "Feature", "FEAT-SEC", **CLOSED),  # restricted parent
        10: wi(10, "Requirement", "SRS-A-1"),
        11: wi(11, "Requirement", "SRS-SEC-1", **{"Custom.Disclosure": "Open"}, **CLOSED),
        12: wi(12, "Requirement", "SRS-SEC-2", **CLOSED),
        13: wi(
            13,
            "Requirement",
            "SRS-A-2",
            **{"System.Title": "Port for Acme Corp", "System.Description": "<p>acme corp asks</p>"},
        ),
        14: wi(
            14, "Requirement", "SRS-A-3", **{"System.Description": "<p>see build.corp.example</p>"}
        ),
        15: wi(
            15,
            "Requirement",
            "SRS-SEC-3",
            **{"System.Description": "<p>on ci.corp.example</p>"},
            **CLOSED,
        ),
        16: wi(16, "Requirement", "SRS-OUT-1", **{"System.AreaPath": "Platform\\Graphics"}),
        17: wi(17, "Requirement", "SRS-SEC-4", **{"System.Title": "Acme Corp variant"}, **CLOSED),
        18: wi(18, "Requirement", "SRS-A-4", **{"System.Description": "<p>Project Bluebird</p>"}),
    }
    link_all(
        items,
        [
            ("parent", 2, 1),
            ("parent", 3, 1),
            ("parent", 10, 2),
            ("parent", 11, 3),  # open child of a restricted parent
            ("parent", 12, 3),
            ("parent", 13, 2),
            ("parent", 14, 2),
            ("parent", 15, 3),
            ("parent", 16, 2),
            ("parent", 17, 3),
            ("parent", 18, 2),
            ("depends_on", 12, 10),  # restricted item linking to an open one
        ],
    )
    return items, [10, 11, 12, 13, 14, 15, 16, 17, 18]


@pytest.fixture
def gated(tmp_path: Path):
    items, roots = gate_items()
    manifest = capture(tmp_path, items, roots)
    policy_file(tmp_path)
    code, out = run(tmp_path, manifest, "out")
    assert code == 0
    return tmp_path, manifest, out, uids(tmp_path)


def test_both_trees_pass_both_checks(gated) -> None:
    _, _, out, ids = gated
    assert_checks_pass(out)
    child = out / "open/spec/features/FEAT-SEC/SRS-SEC-1.md"
    assert child.exists()  # open child of a restricted parent, through a mirror stub
    assert (out / f"open/spec/stubs/{ids[3]}.md").exists()
    # The cross-tier edge sits on the open end, reaching the restricted item by mirror stub.
    srs = (out / "open/spec/features/FEAT-A/SRS-A-1.md").read_text()
    assert "required_by:\n- '[[SRS-SEC-2]]'" in srs
    assert (out / f"open/spec/stubs/{ids[12]}.md").exists()


def test_out_of_scope_area_is_not_exported(gated) -> None:
    _, _, out, ids = gated
    assert "SRS-OUT-1.md" not in {p.name for p in out.rglob("*.md")}
    disposition, detail = coverage(out)[ids[16]]
    assert disposition == "reference" and "out of scope" in detail


def test_client_name_in_open_item_is_replaced_by_its_alias(gated) -> None:
    _, _, out, ids = gated
    open_text = tree_text(out / "open")
    assert "acme" not in open_text.lower()
    item = (out / "open/spec/features/FEAT-A/SRS-A-2.md").read_text()
    assert "title: Port for client-a" in item and "client-a asks" in item
    fields = {(r["uid"], r["field"]): r for r in tsv(out / "fields.tsv")}
    row = fields[(ids[13], "Description")]
    assert row["fidelity"] == "redacted" and "alias client-a" in row["reasons"]
    assert row["source_sha256"] == hashlib.sha256(b"<p>acme corp asks</p>").hexdigest()
    # Restricted items keep the name whole; the alias table is restricted too.
    assert (
        "Acme Corp variant" in (out / "restricted/spec/features/FEAT-SEC/SRS-SEC-4.md").read_text()
    )


def test_internal_host_is_held_in_both_tiers(gated) -> None:
    _, _, out, ids = gated
    names = {p.name for p in out.rglob("*.md")}
    assert "SRS-A-3.md" not in names and "SRS-SEC-3.md" not in names
    cov = coverage(out)
    for ado_id in (14, 15):
        assert cov[ids[ado_id]] == ("reference", "held back: hard exclusion: internal-host")
    queue = {r["uid"]: r for r in tsv(out / "review-queue.tsv")}
    assert queue[ids[14]]["status"] == "hard" and queue[ids[14]]["matches"] == ""
    assert "corp.example" not in (out / "review-queue.tsv").read_text()  # never copied


def test_export_decision_for_a_hard_exclusion_is_refused(gated, capsys) -> None:
    tmp, manifest, out, ids = gated
    row = {r["uid"]: r for r in tsv(out / "review-queue.tsv")}[ids[14]]
    decisions = tmp / "decisions.tsv"
    decisions.write_text(
        "uid\tdecision\tfields_sha256\tinputs_sha256\tpolicy_version\n"
        f"{ids[14]}\texport\t{row['fields_sha256']}\t{row['inputs_sha256']}\t1\n",
        encoding="utf-8",
    )
    code, out2 = run(tmp, manifest, "out2", "--decisions", str(decisions))
    assert code == 1
    assert "refused decision: SRS-A-3" in capsys.readouterr().out
    assert not list(out2.rglob("SRS-A-3.md"))
    summary = json.loads((out2 / "gate.json").read_text())
    assert summary["refused"] and summary["held"][ids[14]].startswith("hard exclusion")
    assert {r["uid"]: r for r in tsv(out2 / "review-queue.tsv")}[ids[14]]["status"] == "refused"


def test_review_hit_waits_for_a_decision(gated) -> None:
    _, _, out, ids = gated
    queue = {r["uid"]: r for r in tsv(out / "review-queue.tsv")}
    assert queue[ids[18]]["status"] == "pending"
    assert queue[ids[18]]["rules"] == "codename" and queue[ids[18]]["matches"] == "Bluebird"
    assert coverage(out)[ids[18]] == ("reference", "held back: review pending: codename")


# --- bound decisions -----------------------------------------------------------------


def approve(tmp: Path, out: Path, uid: str, decision: str = "export") -> Path:
    row = {r["uid"]: r for r in tsv(out / "review-queue.tsv")}[uid]
    path = tmp / "decisions.tsv"
    path.write_text(
        "uid\tdecision\tfields_sha256\tinputs_sha256\tpolicy_version\n"
        f"{uid}\t{decision}\t{row['fields_sha256']}\t{row['inputs_sha256']}\t"
        f"{row['policy_version']}\n",
        encoding="utf-8",
    )
    return path


def rev7(**changes) -> tuple[dict[int, dict], list[int]]:
    fields = {"System.Description": "<p>Bluebird ports</p>", **changes}
    rev = 8 if changes else 7
    items = {
        1: wi(1, "Epic", "EPIC-OS"),
        2: wi(2, "Feature", "FEAT-A"),
        3: wi(3, "Requirement", "SRS-A-1", rev=rev, **fields),
    }
    link_all(items, [("parent", 2, 1), ("parent", 3, 2)])
    return items, [3]


@pytest.mark.parametrize(
    ("change", "policy_text"),
    [
        ({"System.Description": "<p>Bluebird ports, see https://lab.example/run</p>"}, POLICY),
        ({"Custom.Disclosure": "Restricted"}, POLICY),
        ({}, POLICY.replace("version: 1", "version: 2", 1)),
    ],
    ids=["lab-url", "disclosure", "policy-version"],
)
def test_approval_at_revision_7_is_requeued(tmp_path: Path, change: dict, policy_text: str) -> None:
    policy_file(tmp_path)
    items, roots = rev7()
    code, out = run(tmp_path, capture(tmp_path, items, roots), "q1")
    uid = uids(tmp_path)[3]
    assert code == 0 and {r["uid"] for r in tsv(out / "review-queue.tsv")} == {uid}

    decisions = approve(tmp_path, out, uid)
    code, out = run(tmp_path, capture(tmp_path, items, roots), "ok", "--decisions", str(decisions))
    assert code == 0 and (out / "open/spec/features/FEAT-A/SRS-A-1.md").exists()
    assert tsv(out / "review-queue.tsv") == []

    policy_file(tmp_path, policy_text)
    items, roots = rev7(**change)
    code, out = run(tmp_path, capture(tmp_path, items, roots), "re", "--decisions", str(decisions))
    assert code == 0
    assert uids(tmp_path)[3] == uid  # same identity throughout
    assert not list(out.rglob("SRS-A-1.md"))
    queue = {r["uid"]: r for r in tsv(out / "review-queue.tsv")}
    assert queue[uid]["status"] == "stale"
    assert coverage(out)[uid][0] == "reference"


def test_keep_out_and_redact_decisions(tmp_path: Path) -> None:
    policy_file(tmp_path)
    items, roots = rev7()
    manifest = capture(tmp_path, items, roots)
    _, out = run(tmp_path, manifest, "q1")
    uid = uids(tmp_path)[3]
    _, kept = run(
        tmp_path, manifest, "kept", "--decisions", str(approve(tmp_path, out, uid, "keep-out"))
    )
    assert coverage(kept)[uid] == ("reference", "held back: kept out by review")
    assert tsv(kept / "review-queue.tsv") == []
    _, red = run(
        tmp_path, manifest, "red", "--decisions", str(approve(tmp_path, out, uid, "redact"))
    )
    text = (red / "open/spec/features/FEAT-A/SRS-A-1.md").read_text()
    assert "\\[redacted\\] ports" in text and "bluebird" not in text.lower()
    row = {(r["uid"], r["field"]): r for r in tsv(red / "fields.tsv")}[(uid, "Description")]
    assert row["fidelity"] == "redacted" and "redact codename" in row["reasons"]


# --- CLI and decisions file --------------------------------------------------------------


def test_policy_conflicts_with_the_legacy_flags(tmp_path: Path) -> None:
    items, roots = rev7()
    manifest = capture(tmp_path, items, roots)
    policy_file(tmp_path)
    code, out = run(tmp_path, manifest, "out", "--default-tier", "open")
    assert code == 2 and not out.exists()
    argv = ["export", "--capture", str(manifest), "--registry", str(tmp_path / "id.tsv")]
    assert main([*argv, "--out", str(tmp_path / "o"), "--decisions", str(tmp_path / "d")]) == 2


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("", "empty"),
        ("uid\tdecision\n", "header must be"),
        (
            "uid\tdecision\tfields_sha256\tinputs_sha256\tpolicy_version\nx\texport\ta\tb\t1\n",
            "UUIDv7",
        ),
        (
            "uid\tdecision\tfields_sha256\tinputs_sha256\tpolicy_version\n"
            f"0193a5f2-7c1e-7000-8000-000000000001\tapprove\t{'a' * 64}\t{'b' * 64}\t1\n",
            "decision must be",
        ),
        (
            "uid\tdecision\tfields_sha256\tinputs_sha256\tpolicy_version\n"
            f"0193a5f2-7c1e-7000-8000-000000000001\texport\tabc\t{'b' * 64}\t1\n",
            "fields_sha256",
        ),
        (
            "uid\tdecision\tfields_sha256\tinputs_sha256\tpolicy_version\n"
            + f"0193a5f2-7c1e-7000-8000-000000000001\texport\t{'a' * 64}\t{'b' * 64}\t1\n" * 2,
            "second decision",
        ),
        (
            "uid\tdecision\tfields_sha256\tinputs_sha256\tpolicy_version\treplacement\n"
            f"0193a5f2-7c1e-7000-8000-000000000001\texport\t{'a' * 64}\t{'b' * 64}\t1\tX\n",
            "only goes with redact",
        ),
    ],
)
def test_bad_decisions_files_are_refused(tmp_path: Path, text: str, message: str) -> None:
    path = tmp_path / "d.tsv"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(GateError, match=message):
        load_decisions(path)


def test_only_allowlisted_fields_leave_ado(tmp_path: Path) -> None:
    policy_file(tmp_path, POLICY.replace("scope:", "fields: [System.Description]\nscope:", 1))
    items, roots = rev7(**{"System.Description": "<p>plain</p>", "System.Title": "Secret title"})
    code, out = run(tmp_path, capture(tmp_path, items, roots), "out")
    assert code == 0
    text = (out / "open/spec/features/FEAT-A/SRS-A-1.md").read_text()
    assert "Secret title" not in text and "title: SRS-A-1" in text and "plain" in text
    policy_file(tmp_path, POLICY.replace("scope:", "fields: [System.Title]\nscope:", 1))
    code, out = run(tmp_path, capture(tmp_path, items, roots), "out2")
    assert (
        "<!-- field: Description -->"
        not in (out / "open/spec/features/FEAT-A/SRS-A-1.md").read_text()
    )


def test_client_name_in_the_number_cannot_be_aliased(tmp_path: Path) -> None:
    policy_file(tmp_path)
    items = {
        1: wi(1, "Epic", "EPIC-OS"),
        2: wi(2, "Feature", "FEAT-A"),
        3: wi(3, "Requirement", "SRS-ACME-CORP-1"),
    }
    link_all(items, [("parent", 2, 1), ("parent", 3, 2)])
    _, out = run(tmp_path, capture(tmp_path, items, [3]), "out")
    row = tsv(out / "review-queue.tsv")[0]
    assert (row["status"], row["rules"], row["where"]) == (
        "pending",
        "alias-name-in-number",
        "number",
    )


# --- rendered text, identifiers, protected inputs (review of f3b272b) ---------------------


def one_feature(tmp: Path, description: str, **fields) -> Path:
    items = {
        1: wi(1, "Epic", "EPIC-OS"),
        2: wi(2, "Feature", "FEAT-A", **{"System.Description": description}, **fields),
    }
    link_all(items, [("parent", 2, 1)])
    return capture(tmp, items, [2])


@pytest.mark.parametrize("area", ["Platform\\IPC", "Platform\\Closed"], ids=["open", "restricted"])
def test_entity_encoded_host_holds_the_item_in_both_tiers(tmp_path: Path, area: str) -> None:
    policy_file(tmp_path)
    html = "<p>Acme&nbsp;Corp on host&#46;corp&#46;example</p>"
    code, out = run(tmp_path, one_feature(tmp_path, html, **{"System.AreaPath": area}), "out")
    assert code == 0
    assert not list(out.rglob("feature.md"))
    everything = "\n".join(p.read_text() for p in out.rglob("*") if p.is_file())
    assert "corp.example" not in everything
    ids = uids(tmp_path)
    assert coverage(out)[ids[2]][1] == "held back: hard exclusion: internal-host"
    assert_checks_pass(out)


def test_entity_encoded_client_name_is_aliased_in_the_output(tmp_path: Path) -> None:
    policy_file(tmp_path)
    code, out = run(tmp_path, one_feature(tmp_path, "<p>Acme&nbsp;Corp&#32;asks</p>"), "out")
    assert code == 0
    text = (out / "open/spec/features/FEAT-A/feature.md").read_text()
    assert "client-a asks" in text and "acme" not in text.lower()


def test_name_split_by_markup_waits_for_review(tmp_path: Path) -> None:
    policy_file(tmp_path)
    _, out = run(tmp_path, one_feature(tmp_path, "<p><b>Acme</b> Corp asks</p>"), "out")
    row = tsv(out / "review-queue.tsv")[0]
    assert (row["status"], row["rules"], row["matches"]) == (
        "pending",
        "alias-name-remains",
        "Acme Corp",
    )
    assert "acme" not in tree_text(out / "open").lower()


def linked_numbers() -> tuple[dict[int, dict], list[int]]:
    items = {
        1: wi(1, "Epic", "EPIC-OS"),
        2: wi(2, "Feature", "FEAT-A"),
        3: wi(3, "Feature", "FEAT-ACME-CORP-2"),
        4: wi(4, "Requirement", "SRS-X-1"),  # an open child of the held Feature
        5: wi(5, "Feature", "FEAT-SEC", **CLOSED),
        6: wi(6, "Requirement", "SRS-ACME-CORP-7", **CLOSED),  # restricted, linked from open
    }
    link_all(
        items,
        [
            ("parent", 2, 1),
            ("parent", 3, 1),
            ("parent", 4, 3),
            ("parent", 5, 1),
            ("parent", 6, 5),
            ("related", 2, 3),
            ("depends_on", 6, 4),
            ("affects", 2, 6),
        ],
    )
    return items, [2, 3, 4, 6]


def open_bytes(out: Path) -> str:
    paths = [str(p.relative_to(out / "open")) for p in (out / "open").rglob("*")]
    return "\n".join(paths) + "\n" + tree_text(out / "open")


@pytest.mark.parametrize("decision", [None, "keep-out"])
def test_identifier_under_review_is_absent_from_the_open_tree(
    tmp_path: Path, decision: str | None
) -> None:
    policy_file(tmp_path)
    manifest = capture(tmp_path, *linked_numbers())
    code, out = run(tmp_path, manifest, "out")
    ids = uids(tmp_path)
    if decision:
        code, out = run(
            tmp_path, manifest, "out2", "--decisions", str(approve(tmp_path, out, ids[3], decision))
        )
    assert code == 0
    text = open_bytes(out).upper()
    assert "ACME" not in text  # neither number, in no path, link or stub
    assert (out / "open/spec/features/FEAT-A/feature.md").exists()
    assert "SRS-ACME-CORP-7" in tree_text(out / "restricted")  # whole in its own tier
    assert coverage(out)[ids[4]][0] in ("reference", "excluded")  # its path names FEAT-ACME-...
    assert_checks_pass(out)


def test_export_decision_clears_the_number(tmp_path: Path) -> None:
    policy_file(tmp_path)
    manifest = capture(tmp_path, *linked_numbers())
    _, out = run(tmp_path, manifest, "out")
    ids = uids(tmp_path)
    decisions = approve(tmp_path, out, ids[3])
    code, out = run(tmp_path, manifest, "out2", "--decisions", str(decisions))
    assert code == 0
    assert (out / "open/spec/features/FEAT-ACME-CORP-2/feature.md").exists()
    assert (out / "open/spec/features/FEAT-ACME-CORP-2/SRS-X-1.md").exists()
    assert "SRS-ACME-CORP-7" not in open_bytes(out)  # never decided: still hidden
    assert_checks_pass(out)


@pytest.mark.parametrize("which", ["policy", "alias-table", "decisions"])
def test_overwrite_never_removes_gate_inputs(tmp_path: Path, which: str) -> None:
    items, roots = rev7()
    manifest = capture(tmp_path, items, roots)
    policy_file(tmp_path)
    code, first = run(tmp_path, manifest, "q1")
    assert code == 0
    decisions = approve(tmp_path, first, uids(tmp_path)[3])
    before = (tmp_path / "identity.tsv").read_bytes()
    out = tmp_path / "out"
    out.mkdir()
    inputs = {
        "policy": out / "policy.yaml",
        "alias-table": out / "clients.yaml",
        "decisions": out / "decisions.tsv",
    }
    policy = tmp_path / "policy.yaml"
    if which in ("policy", "alias-table"):
        policy = out / "policy.yaml"
        policy.write_text(POLICY, encoding="utf-8")
        target = out / "clients.yaml" if which == "alias-table" else tmp_path / "clients.yaml"
        if which == "alias-table":
            target.write_text(CLIENTS, encoding="utf-8")
        else:
            policy.write_text(
                POLICY.replace("aliases: [clients.yaml]", f"aliases: [{target}]"), encoding="utf-8"
            )
    else:
        inputs["decisions"].write_bytes(decisions.read_bytes())
    protected = inputs[which]
    content = protected.read_bytes()
    argv = [
        "export",
        "--capture",
        str(manifest),
        "--registry",
        str(tmp_path / "identity.tsv"),
        "--out",
        str(out),
        "--overwrite",
        "--policy",
        str(policy),
    ]
    if which == "decisions":
        argv += ["--decisions", str(protected)]
    assert main(argv) == 3
    assert protected.read_bytes() == content
    assert (tmp_path / "identity.tsv").read_bytes() == before


# --- second review of 1258423 ------------------------------------------------------------


@pytest.mark.parametrize("decision", [None, "keep-out"])
def test_prose_mention_of_a_hidden_number_holds_the_mentioning_item(
    tmp_path: Path, decision: str | None
) -> None:
    policy_file(tmp_path)
    items, roots = linked_numbers()
    items[2]["fields"]["System.Description"] = "<p>Related to FEAT-ACME-CORP-2</p>"
    items[5]["fields"]["System.Title"] = "Variant of feat acme corp 2"  # restricted: fine
    manifest = capture(tmp_path, items, roots)
    code, out = run(tmp_path, manifest, "out")
    ids = uids(tmp_path)
    if decision:
        decisions = approve(tmp_path, out, ids[3], decision)
        code, out = run(tmp_path, manifest, "out2", "--decisions", str(decisions))
    assert code == 0
    assert "ACME" not in open_bytes(out).upper()
    queue = {r["uid"]: r for r in tsv(out / "review-queue.tsv")}
    assert queue[ids[2]]["rules"] == "hidden-identifier"
    assert queue[ids[2]]["matches"] == "FEAT-ACME-CORP-2"
    assert coverage(out)[ids[2]][1].endswith("names an identifier under review")
    assert (out / "restricted/spec/features/FEAT-SEC/feature.md").exists()
    assert_checks_pass(out)


def test_restricted_child_with_hidden_number_under_an_open_parent(tmp_path: Path) -> None:
    policy_file(tmp_path)
    items = {
        1: wi(1, "Epic", "EPIC-OS"),
        2: wi(2, "Feature", "FEAT-A"),
        3: wi(3, "Requirement", "SRS-ACME-CORP-1", **{"Custom.Disclosure": "Restricted"}),
    }
    link_all(items, [("parent", 2, 1), ("parent", 3, 2)])
    code, out = run(tmp_path, capture(tmp_path, items, [3]), "out")
    assert code == 0
    ids = uids(tmp_path)
    assert "ACME" not in open_bytes(out).upper()
    assert coverage(out)[ids[3]] == (
        "reference",
        "held back: parent edge would show an identifier under review",
    )
    edge = f"parent:{ids[3]}:{ids[2]}"
    assert coverage(out)[edge][0] == "withheld"
    assert_checks_pass(out)


def test_redaction_that_introduces_a_hard_match_is_refused(tmp_path: Path, capsys) -> None:
    policy_file(tmp_path)
    manifest = one_feature(tmp_path, "<p>bluebird</p>")
    _, out = run(tmp_path, manifest, "out")
    uid = uids(tmp_path)[2]
    row = {r["uid"]: r for r in tsv(out / "review-queue.tsv")}[uid]
    decisions = tmp_path / "decisions.tsv"
    decisions.write_text(
        "uid\tdecision\tfields_sha256\tinputs_sha256\tpolicy_version\treplacement\n"
        f"{uid}\tredact\t{row['fields_sha256']}\t{row['inputs_sha256']}\t1\thost.corp.example\n",
        encoding="utf-8",
    )
    code, out = run(tmp_path, manifest, "out2", "--decisions", str(decisions))
    assert code == 1 and "redact refused" in capsys.readouterr().out
    assert not list(out.rglob("feature.md"))
    everything = "\n".join(p.read_text() for p in out.rglob("*") if p.is_file())
    assert "corp.example" not in everything
    assert {r["uid"]: r for r in tsv(out / "review-queue.tsv")}[uid]["status"] == "refused"
    assert_checks_pass(out)


# --- Disclosure from ADO tags (BS-021) ----------------------------------------------------

TAGS = "  tags: {open: 'disclosure:open', restricted: 'disclosure:restricted'}\n"
TAGGED_POLICY = POLICY.replace("disclosure:\n", "disclosure:\n" + TAGS, 1)


def feature_tier(out: Path) -> str:
    """The tier FEAT-A was written in: its full file is in exactly one tree."""
    feature = "spec/features/FEAT-A/feature.md"
    written = [t for t in ("open", "restricted") if (out / t / feature).exists()]
    assert len(written) == 1, written
    return written[0]


@pytest.mark.parametrize(
    ("fields", "tier", "note"),
    [
        ({"System.Tags": "team-a; DISCLOSURE:Open", **CLOSED}, "open", None),
        ({"System.Tags": "disclosure:restricted"}, "restricted", None),
        ({"System.Tags": "Disclosure:Restricted", **CLOSED}, "restricted", None),
        ({"System.Tags": "disclosure:open", **CLOSED}, "open", None),  # tag over area
        ({"Custom.Disclosure": "Open", "System.Tags": "disclosure:open", **CLOSED}, "open", None),
        ({"Custom.Disclosure": "Restricted", "System.Tags": "x"}, "restricted", None),
        (
            {"Custom.Disclosure": "Open", "System.Tags": "disclosure:restricted"},
            "restricted",
            "disagrees with the 'disclosure:restricted' tag",
        ),
        (
            {"Custom.Disclosure": "Restricted", "System.Tags": "disclosure:open"},
            "restricted",
            "disagrees with the 'disclosure:open' tag",
        ),
        (
            {"System.Tags": "disclosure:open; Disclosure:Restricted"},
            "restricted",
            "both disclosure tags are set",
        ),
        ({"System.Tags": ""}, "open", None),  # no field, no tag: area default
        ({"System.Tags": "disclosure:opened", **CLOSED}, "restricted", None),
    ],
    ids=[
        "open-tag-any-case",
        "restricted-tag",
        "restricted-tag-closed-area",
        "open-tag-over-area-default",
        "field-and-tag-agree",
        "field-without-disclosure-tag",
        "open-field-restricted-tag",
        "restricted-field-open-tag",
        "both-tags",
        "area-default",
        "similar-tag-is-not-a-disclosure-tag",
    ],
)
def test_disclosure_from_tags(tmp_path: Path, fields: dict, tier: str, note: str | None) -> None:
    policy_file(tmp_path, TAGGED_POLICY)
    code, out = run(tmp_path, one_feature(tmp_path, "<p>Ports</p>", **fields), "out")
    assert code == 0
    assert feature_tier(out) == tier
    notes = json.loads((out / "gate.json").read_text())["notes"]
    if note is None:
        assert notes == []
    else:
        assert len(notes) == 1 and note in notes[0] and "treated as restricted" in notes[0]
    assert_checks_pass(out)


def test_policy_without_tags_ignores_them(tmp_path: Path) -> None:
    policy_file(tmp_path)
    tags = {"System.Tags": "disclosure:open; disclosure:restricted"}
    _, out = run(tmp_path, one_feature(tmp_path, "<p>Ports</p>", **CLOSED, **tags), "closed")
    assert feature_tier(out) == "restricted"
    assert json.loads((out / "gate.json").read_text())["notes"] == []
    _, out = run(tmp_path, one_feature(tmp_path, "<p>Ports</p>", **tags), "ipc")
    assert feature_tier(out) == "open"


@pytest.mark.parametrize(
    "later",
    [{"System.Tags": "disclosure:restricted"}, {"System.Tags": "team-a"}, {}],
    ids=["restricted", "removed", "no-tags-field"],
)
def test_approval_with_open_tag_is_requeued_when_the_tag_changes(
    tmp_path: Path, later: dict
) -> None:
    policy_file(tmp_path, TAGGED_POLICY)
    items, roots = rev7(**{"System.Tags": "disclosure:open", **CLOSED})
    code, out = run(tmp_path, capture(tmp_path, items, roots), "q1")
    uid = uids(tmp_path)[3]
    assert code == 0
    assert {r["uid"]: r["tier"] for r in tsv(out / "review-queue.tsv")} == {uid: "open"}

    decisions = approve(tmp_path, out, uid)
    code, out = run(tmp_path, capture(tmp_path, items, roots), "ok", "--decisions", str(decisions))
    assert code == 0 and (out / "open/spec/features/FEAT-A/SRS-A-1.md").exists()
    assert tsv(out / "review-queue.tsv") == []

    # A tag spelled in another case means the same: the decision still holds.
    items, roots = rev7(**{"System.Tags": "Disclosure:OPEN", **CLOSED})
    code, out = run(
        tmp_path, capture(tmp_path, items, roots), "case", "--decisions", str(decisions)
    )
    assert code == 0 and tsv(out / "review-queue.tsv") == []

    items, roots = rev7(**later, **CLOSED)
    code, out = run(tmp_path, capture(tmp_path, items, roots), "re", "--decisions", str(decisions))
    assert code == 0
    assert uids(tmp_path)[3] == uid
    assert not list(out.rglob("SRS-A-1.md"))
    queue = {r["uid"]: r for r in tsv(out / "review-queue.tsv")}
    assert queue[uid]["status"] == "stale"
    assert queue[uid]["tier"] == "restricted"


def test_tags_do_not_stale_decisions_under_a_policy_without_them(tmp_path: Path) -> None:
    policy_file(tmp_path)
    items, roots = rev7()
    _, out = run(tmp_path, capture(tmp_path, items, roots), "q1")
    decisions = approve(tmp_path, out, uids(tmp_path)[3])
    items, roots = rev7(**{"System.Tags": "disclosure:restricted"})
    code, out = run(tmp_path, capture(tmp_path, items, roots), "ok", "--decisions", str(decisions))
    assert code == 0 and tsv(out / "review-queue.tsv") == []
    assert (out / "open/spec/features/FEAT-A/SRS-A-1.md").exists()
