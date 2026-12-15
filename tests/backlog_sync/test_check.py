"""backlog-sync check on synthetic trees: every BS-001 acceptance case."""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from workflow_automations.backlog_sync.check import check_combined, check_open
from workflow_automations.backlog_sync.cli import main


def uid(n: int) -> str:
    """A fixed UUIDv7 per test item; same leading timestamp for every n."""
    return f"0193a5f2-7c1e-7{n:03x}-9d40-{n:012x}"


def write_item(root: Path, rel: str, meta: dict, body: str = "") -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "---\n" + yaml.safe_dump(meta, sort_keys=False) + "---\n" + body
    path.write_text(text, encoding="utf-8")


def full(n: int, number: str, kind: str, tier: str = "open", **extra) -> dict:
    meta = {"uid": uid(n), "number": number, "type": kind, "tier": tier, "title": f"{number} title"}
    meta.update(extra)
    return meta


def link(number: str) -> str:
    return f"[[{number}]]"


DESC = "<!-- field: Description -->\nText.\n"


SRS_IPC_0001_BODY = DESC + "<!-- field: AcceptanceCriteria -->\n- AC-1: rejects a send when full.\n"


def write_srs_ipc_0001(root: Path, **extra) -> None:
    write_item(
        root,
        "spec/features/FEAT-IPC/SRS-IPC-0001-capacity.md",
        full(
            4,
            "SRS-IPC-0001",
            "Requirement",
            parent=link("FEAT-IPC"),
            depends_on=[link("SRS-IPC-0002")],
            **extra,
        ),
        SRS_IPC_0001_BODY,
    )


def clean_open(root: Path) -> None:
    """Epic -> Feature -> {UserStory, SRS-1}; SRS-2 under the story; a TestCase."""
    write_item(root, "spec/epics/EPIC-OS.md", full(1, "EPIC-OS", "Epic"), DESC)
    write_item(
        root,
        "spec/features/FEAT-IPC/feature.md",
        full(2, "FEAT-IPC", "Feature", parent=link("EPIC-OS"), likec4=["kernel.ipc"]),
        DESC + "<!-- field: AcceptanceCriteria -->\n",
    )
    write_item(
        root,
        "spec/scenarios/US-0042/story.md",
        full(3, "US-0042", "UserStory", parent=link("FEAT-IPC"), view="send-message"),
        DESC,
    )
    write_srs_ipc_0001(root)
    write_item(
        root,
        "spec/scenarios/US-0042/SRS-IPC-0002.md",
        full(5, "SRS-IPC-0002", "Requirement", parent=link("US-0042")),
        DESC,
    )
    write_item(
        root,
        "test-cases/TC-IPC-0001-full-port.md",
        full(6, "TC-IPC-0001", "TestCase", tests=[link("SRS-IPC-0001")]),
        "<!-- field: Steps -->\n1. Fill the port.\n",
    )


def rules(findings) -> list[str]:
    return sorted(f.rule for f in findings)


@pytest.fixture
def open_tree(tmp_path: Path) -> Path:
    root = tmp_path / "open"
    clean_open(root)
    return root


def test_clean_tree_exits_zero(open_tree: Path, capsys) -> None:
    assert check_open(open_tree) == []
    assert main(["check", "--open", str(open_tree)]) == 0


def test_epic_grouped_feature_passes(open_tree: Path) -> None:
    assert check_open(open_tree) == []  # FEAT-IPC has Epic parent EPIC-OS


@pytest.mark.parametrize(
    ("mutate", "rule", "file_part"),
    [
        # duplicate uid
        (
            lambda r: write_item(r, "spec/epics/EPIC-B.md", {**full(1, "EPIC-B", "Epic")}, DESC),
            "unique-uid",
            "EPIC-",
        ),
        # a Requirement with two parents (second via an inverse `children` key)
        (
            lambda r: write_item(
                r,
                "spec/features/FEAT-OTHER/feature.md",
                full(9, "FEAT-OTHER", "Feature", children=[link("SRS-IPC-0001")]),
                DESC,
            ),
            "parent",
            "SRS-IPC-0001",
        ),
        # a UserStory without a Feature
        (
            lambda r: write_item(
                r, "spec/scenarios/US-0099/story.md", full(9, "US-0099", "UserStory"), DESC
            ),
            "parent",
            "US-0099",
        ),
        # a dangling link
        (
            lambda r: write_item(
                r,
                "spec/features/FEAT-IPC/SRS-IPC-0009.md",
                full(
                    9,
                    "SRS-IPC-0009",
                    "Requirement",
                    parent=link("FEAT-IPC"),
                    depends_on=[link("SRS-NOPE-1")],
                ),
                DESC,
            ),
            "link",
            "SRS-IPC-0009",
        ),
        # a parent cycle between two Epics
        (
            lambda r: (
                write_item(
                    r,
                    "spec/epics/EPIC-A.md",
                    full(9, "EPIC-A", "Epic", parent=link("EPIC-B")),
                    DESC,
                ),
                write_item(
                    r,
                    "spec/epics/EPIC-B.md",
                    full(10, "EPIC-B", "Epic", parent=link("EPIC-A")),
                    DESC,
                ),
            ),
            "parent-cycle",
            "EPIC-",
        ),
        # a missing tier
        (
            lambda r: write_item(
                r,
                "spec/epics/EPIC-T.md",
                {k: v for k, v in full(9, "EPIC-T", "Epic").items() if k != "tier"},
                DESC,
            ),
            "tier",
            "EPIC-T",
        ),
        # a stub with text
        (
            lambda r: write_item(
                r,
                f"spec/stubs/{uid(9)}.md",
                {
                    "uid": uid(9),
                    "number": "FEAT-S",
                    "type": "Feature",
                    "stub": "mirror",
                    "tier": "restricted",
                },
                "Secret\n",
            ),
            "stub",
            "spec/stubs",
        ),
        # a malformed field marker
        (
            lambda r: write_item(
                r,
                "spec/epics/EPIC-M.md",
                full(9, "EPIC-M", "Epic"),
                "<!--field: Description-->\nText\n",
            ),
            "field-marker",
            "EPIC-M",
        ),
    ],
    ids=[
        "duplicate-uid",
        "two-parents",
        "story-without-feature",
        "dangling-link",
        "parent-cycle",
        "missing-tier",
        "stub-with-text",
        "malformed-marker",
    ],
)
def test_each_rule_fails_with_one_message(
    open_tree: Path, mutate, rule: str, file_part: str, capsys
) -> None:
    mutate(open_tree)
    findings = check_open(open_tree)
    matching = [f for f in findings if f.rule == rule]
    assert len(matching) == 1, findings
    assert file_part in matching[0].path
    assert main(["check", "--open", str(open_tree)]) == 1
    out = capsys.readouterr().out
    assert f": {rule}: " in out


def test_dependency_cycle(open_tree: Path) -> None:
    write_item(
        open_tree,
        "spec/scenarios/US-0042/SRS-IPC-0002.md",
        full(
            5,
            "SRS-IPC-0002",
            "Requirement",
            parent=link("US-0042"),
            blocked_by=[link("SRS-IPC-0001")],
        ),
        DESC,
    )
    assert rules(check_open(open_tree)) == ["dependency-cycle"]


def test_stub_with_parent_or_outside_stubs_fails(open_tree: Path) -> None:
    write_item(
        open_tree,
        "spec/features/FEAT-IPC/stub.md",
        {
            "uid": uid(9),
            "number": "SRS-S-1",
            "type": "Requirement",
            "stub": "reference",
            "tier": "withheld",
            "parent": link("FEAT-IPC"),
        },
    )
    assert rules(check_open(open_tree)) == ["layout", "stub"]


def test_layout_depends_only_on_numbers(open_tree: Path) -> None:
    src = open_tree / "spec/features/FEAT-IPC/feature.md"
    dst = open_tree / "spec/features/kernel/ipc/index.md"
    dst.parent.mkdir(parents=True)
    shutil.move(src, dst)
    assert "layout" in rules(check_open(open_tree))


def test_same_edge_from_either_end_is_the_same_graph(tmp_path: Path) -> None:
    from workflow_automations.backlog_sync.check import _Graph, load_tree

    a = tmp_path / "a"
    clean_open(a)
    b = tmp_path / "b"
    clean_open(b)
    # In b, store SRS-1 depends_on SRS-2 on SRS-2 as `required_by`.
    write_item(
        b,
        "spec/features/FEAT-IPC/SRS-IPC-0001-capacity.md",
        full(4, "SRS-IPC-0001", "Requirement", parent=link("FEAT-IPC")),
        DESC,
    )
    write_item(
        b,
        "spec/scenarios/US-0042/SRS-IPC-0002.md",
        full(
            5,
            "SRS-IPC-0002",
            "Requirement",
            parent=link("US-0042"),
            required_by=[link("SRS-IPC-0001")],
        ),
        DESC,
    )
    assert check_open(b) == []

    def edges(root: Path) -> set:
        tree = load_tree(root, "open")
        return _Graph({u: ("open", i) for u, i in tree.items.items()}).edges

    assert edges(a) == edges(b)
    assert ("depends_on", uid(4), uid(5)) in edges(b)

    # Writing the edge on both ends is an error, not a second edge.
    write_item(
        b,
        "spec/features/FEAT-IPC/SRS-IPC-0001-capacity.md",
        full(
            4,
            "SRS-IPC-0001",
            "Requirement",
            parent=link("FEAT-IPC"),
            depends_on=[link("SRS-IPC-0002")],
        ),
        DESC,
    )
    assert rules(check_open(b)) == ["edge-twice"]


def test_new_items_in_the_same_millisecond_get_distinct_numbers_and_paths(open_tree: Path) -> None:
    # Same 48-bit timestamp (and same first 8 hex digits); only random bits differ.
    first = "0193a5f2-7c1e-7aaa-9d40-000000000001"
    second = "0193a5f2-7c1e-7aaa-9d40-000000000002"
    for u in (first, second):
        number = f"NEW-{u}"
        write_item(
            open_tree,
            f"spec/features/FEAT-IPC/{number}.md",
            {
                "uid": u,
                "number": number,
                "type": "Requirement",
                "tier": "open",
                "title": "new",
                "parent": link("FEAT-IPC"),
            },
            DESC,
        )
    write_item(
        open_tree,
        "spec/features/FEAT-IPC/SRS-IPC-0001-capacity.md",
        full(
            4,
            "SRS-IPC-0001",
            "Requirement",
            parent=link("FEAT-IPC"),
            depends_on=[link("SRS-IPC-0002"), link(f"NEW-{first}")],
        ),
        DESC,
    )
    assert check_open(open_tree) == []


def test_open_tree_with_mirror_stub_for_restricted_parent(open_tree: Path) -> None:
    write_item(
        open_tree,
        f"spec/stubs/{uid(20)}.md",
        {
            "uid": uid(20),
            "number": "FEAT-SEC",
            "type": "Feature",
            "stub": "mirror",
            "tier": "restricted",
        },
    )
    write_item(
        open_tree,
        "spec/features/FEAT-SEC/SRS-SEC-0001.md",
        full(21, "SRS-SEC-0001", "Requirement", parent=link("FEAT-SEC")),
        DESC,
    )
    assert check_open(open_tree) == []


# --- combined mode -------------------------------------------------------------------


def coverage_rows(items: dict[str, str], edges: list[tuple[str, str, str]] = ()) -> str:
    lines = ["record\tkey\tdisposition\tdetail"]
    lines += [f"item\t{u}\t{d}\t" for u, d in items.items()]
    lines += [f"edge\t{k}:{f}:{t}\twritten\t" for k, f, t in edges]
    return "\n".join(lines) + "\n"


OPEN_EDGES = [
    ("parent", uid(2), uid(1)),
    ("parent", uid(3), uid(2)),
    ("parent", uid(4), uid(2)),
    ("parent", uid(5), uid(3)),
    ("depends_on", uid(4), uid(5)),
    ("tests", uid(6), uid(4)),
]


def mirror_stub(root: Path, n: int, number: str, kind: str) -> None:
    write_item(
        root,
        f"spec/stubs/{uid(n)}.md",
        {"uid": uid(n), "number": number, "type": kind, "stub": "mirror", "tier": "restricted"},
    )


@pytest.fixture
def pair(tmp_path: Path):
    """Open tree with mirror stubs; restricted tree holding that Feature and an SRS.

    Edges between an open and a restricted item sit on the open end (spec: payload-first
    placement): EPIC-OS `children` FEAT-SEC, and SRS-IPC-0001 `required_by` the
    restricted SRS-SEC-0002, so the edge keeps its direction (SRS-SEC-0002 waits).
    """
    open_root = tmp_path / "open"
    clean_open(open_root)
    restricted = tmp_path / "restricted"
    mirror_stub(open_root, 20, "FEAT-SEC", "Feature")
    mirror_stub(open_root, 22, "SRS-SEC-0002", "Requirement")
    write_item(
        open_root,
        "spec/epics/EPIC-OS.md",
        full(1, "EPIC-OS", "Epic", children=[link("FEAT-SEC")]),
        DESC,
    )
    write_srs_ipc_0001(open_root, required_by=[link("SRS-SEC-0002")])
    write_item(
        open_root,
        "spec/features/FEAT-SEC/SRS-SEC-0001.md",
        full(21, "SRS-SEC-0001", "Requirement", parent=link("FEAT-SEC")),
        DESC,
    )
    write_item(
        restricted,
        "spec/features/FEAT-SEC/feature.md",
        full(20, "FEAT-SEC", "Feature", tier="restricted"),
        DESC,
    )
    write_item(
        restricted,
        "spec/features/FEAT-SEC/SRS-SEC-0002.md",
        full(
            22,
            "SRS-SEC-0002",
            "Requirement",
            tier="restricted",
            parent=link("FEAT-SEC"),
        ),
        DESC,
    )
    items = {uid(n): "exported" for n in (1, 2, 3, 4, 5, 6, 21, 20, 22)}
    edges = OPEN_EDGES + [
        ("parent", uid(21), uid(20)),
        ("parent", uid(20), uid(1)),
        ("parent", uid(22), uid(20)),
        ("depends_on", uid(22), uid(4)),
    ]
    items[uid(20)] = "mirror"  # the open tree shows FEAT-SEC as a mirror stub
    items[uid(22)] = "mirror"  # and SRS-SEC-0002
    coverage = tmp_path / "coverage.tsv"
    coverage.write_text(coverage_rows(items, edges), encoding="utf-8")
    return open_root, restricted, coverage, items, edges


def test_combined_restricted_links_to_open_passes(pair, capsys) -> None:
    open_root, restricted, coverage, _, _ = pair
    assert check_combined(open_root, restricted, coverage) == []
    assert check_open(open_root) == []
    argv = ["check", "--combined", str(open_root), str(restricted), "--coverage", str(coverage)]
    assert main(argv) == 0


def test_mirror_without_restricted_file_fails(pair) -> None:
    open_root, restricted, coverage, _, _ = pair
    (restricted / "spec/features/FEAT-SEC/feature.md").unlink()
    found = check_combined(open_root, restricted, coverage)
    assert "mirror" in rules(found)


def test_mirror_needs_exactly_one_mirror_row(pair) -> None:
    open_root, restricted, coverage, items, edges = pair
    del items[uid(20)]
    coverage.write_text(coverage_rows(items, edges), encoding="utf-8")
    assert "coverage" in rules(check_combined(open_root, restricted, coverage))

    text = coverage_rows({**items, uid(20): "mirror"}, edges) + f"item\t{uid(20)}\tmirror\t\n"
    coverage.write_text(text, encoding="utf-8")
    found = check_combined(open_root, restricted, coverage)
    assert [f.detail for f in found if f.rule == "coverage"] == [
        f"2 coverage rows for uid {uid(20)}; expected one"
    ]


def held_back_parent(open_root: Path, coverage: Path, items: dict, edges: list) -> None:
    """An open child whose parent Feature is held back in both tiers."""
    write_item(
        open_root,
        f"spec/stubs/{uid(30)}.md",
        {
            "uid": uid(30),
            "number": "FEAT-HELD",
            "type": "Feature",
            "stub": "reference",
            "tier": "withheld",
        },
    )
    write_item(
        open_root,
        "spec/features/FEAT-HELD/SRS-OPEN-0001.md",
        full(31, "SRS-OPEN-0001", "Requirement", parent=link("FEAT-HELD")),
        DESC,
    )
    items.update({uid(30): "reference", uid(31): "exported"})
    edges.append(("parent", uid(31), uid(30)))
    coverage.write_text(coverage_rows(items, edges), encoding="utf-8")


def test_reference_stub_needs_its_disposition(pair) -> None:
    open_root, restricted, coverage, items, edges = pair
    held_back_parent(open_root, coverage, items, edges)
    argv = ["check", "--combined", str(open_root), str(restricted), "--coverage", str(coverage)]
    assert main(argv) == 0

    del items[uid(30)]
    coverage.write_text(coverage_rows(items, edges), encoding="utf-8")
    assert main(argv) == 1
    found = check_combined(open_root, restricted, coverage)
    assert [f.rule for f in found] == ["coverage", "coverage"]
    assert f"edge parent:{uid(31)}:{uid(30)} has no item row for {uid(30)}" in found[0].detail
    assert f"no coverage row for uid {uid(30)}" in found[1].detail


def test_reference_stub_with_payload_fails(pair) -> None:
    open_root, restricted, coverage, items, edges = pair
    held_back_parent(open_root, coverage, items, edges)
    write_item(
        open_root,
        f"spec/stubs/{uid(30)}.md",
        {
            "uid": uid(30),
            "number": "FEAT-HELD",
            "type": "Feature",
            "stub": "reference",
            "tier": "withheld",
            "title": "leaked",
        },
    )
    assert "stub" in rules(check_combined(open_root, restricted, coverage))


def test_edges_on_disk_must_match_written_coverage(pair) -> None:
    open_root, restricted, coverage, items, edges = pair
    coverage.write_text(coverage_rows(items, edges[:-1]), encoding="utf-8")
    found = check_combined(open_root, restricted, coverage)
    assert [f.rule for f in found] == ["coverage"]
    assert "on disk but not `written`" in found[0].detail


def test_cli_usage_errors(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["check", "--combined", str(tmp_path), str(tmp_path)])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        main(["check", "--open", str(tmp_path / "missing")])
    assert exc.value.code == 2


# --- review regressions (literal files where parsing matters) -------------------------


def literal(root: Path, rel: str, text: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def test_combined_rejects_open_link_to_private_target_without_stub(pair) -> None:
    open_root, restricted, coverage, items, edges = pair
    write_item(
        restricted,
        "spec/features/FEAT-SEC/SRS-SEC-0003.md",
        full(23, "SRS-SEC-0003", "Requirement", tier="restricted", parent=link("FEAT-SEC")),
        DESC,
    )
    # Open SRS-IPC-0001 affects restricted SRS-SEC-0003 with no stub in the open tree.
    write_srs_ipc_0001(
        open_root, required_by=[link("SRS-SEC-0002")], affects=[link("SRS-SEC-0003")]
    )
    items[uid(23)] = "exported"
    edges.extend([("parent", uid(23), uid(20)), ("affects", uid(4), uid(23))])
    coverage.write_text(coverage_rows(items, edges), encoding="utf-8")
    found = check_combined(open_root, restricted, coverage)
    assert [f.rule for f in found] == ["open-link"]
    assert "SRS-SEC-0003" in found[0].detail

    # Repaired: a mirror stub for the target in the open tree.
    mirror_stub(open_root, 23, "SRS-SEC-0003", "Requirement")
    items[uid(23)] = "mirror"
    coverage.write_text(coverage_rows(items, edges), encoding="utf-8")
    assert check_combined(open_root, restricted, coverage) == []
    assert check_open(open_root) == []


def test_case_variant_uids_cannot_share_a_tree(open_tree: Path) -> None:
    upper = uid(2).upper()
    literal(
        open_tree,
        "spec/features/FEAT-UP/feature.md",
        f"---\nuid: {upper}\nnumber: FEAT-UP\ntype: Feature\ntier: open\ntitle: Up\n---\n",
    )
    assert rules(check_open(open_tree)) == ["uid"]


def test_duplicate_parent_keys_do_not_pass(open_tree: Path) -> None:
    literal(
        open_tree,
        "spec/features/FEAT-IPC/SRS-IPC-0007.md",
        f"---\nuid: {uid(40)}\nnumber: SRS-IPC-0007\ntype: Requirement\ntier: open\n"
        "title: T\nparent: '[[US-0042]]'\nparent: '[[FEAT-IPC]]'\n---\n",
    )
    assert rules(check_open(open_tree)) == ["duplicate-key"]


@pytest.mark.parametrize("spelling", ["tests", "tested_by"])
def test_tests_edge_must_start_at_a_test_case(open_tree: Path, spelling: str) -> None:
    write_item(open_tree, "spec/features/FEAT-B/feature.md", full(41, "FEAT-B", "Feature"), DESC)
    if spelling == "tests":
        literal(
            open_tree,
            "spec/features/FEAT-IPC/feature.md",
            f"---\nuid: {uid(2)}\nnumber: FEAT-IPC\ntype: Feature\ntier: open\ntitle: T\n"
            "parent: '[[EPIC-OS]]'\ntests: ['[[FEAT-B]]']\n---\n" + DESC,
        )
    else:
        literal(
            open_tree,
            "spec/features/FEAT-B/feature.md",
            f"---\nuid: {uid(41)}\nnumber: FEAT-B\ntype: Feature\ntier: open\ntitle: T\n"
            "tested_by: ['[[FEAT-IPC]]']\n---\n" + DESC,
        )
    assert rules(check_open(open_tree)) == ["tests"]


def test_tested_by_from_a_real_test_case_passes(open_tree: Path) -> None:
    write_item(
        open_tree,
        "test-cases/TC-IPC-0001-full-port.md",
        full(6, "TC-IPC-0001", "TestCase"),
        "<!-- field: Steps -->\n1. Fill.\n",
    )
    write_item(
        open_tree,
        "spec/features/FEAT-IPC/SRS-IPC-0001-capacity.md",
        full(
            4,
            "SRS-IPC-0001",
            "Requirement",
            parent=link("FEAT-IPC"),
            depends_on=[link("SRS-IPC-0002")],
            tested_by=[link("TC-IPC-0001")],
        ),
        DESC,
    )
    assert check_open(open_tree) == []


@pytest.mark.parametrize(
    ("target", "expect"),
    [("SRS-IPC-0002", []), ("SRS-999", ["reference"]), ("FEAT-SEC", [])],
    ids=["existing", "missing", "stub"],
)
def test_composition_references_resolve(open_tree: Path, target: str, expect: list) -> None:
    write_item(
        open_tree,
        f"spec/stubs/{uid(20)}.md",
        {
            "uid": uid(20),
            "number": "FEAT-SEC",
            "type": "Feature",
            "stub": "mirror",
            "tier": "restricted",
        },
    )
    write_item(
        open_tree,
        "spec/features/FEAT-IPC/SRS-IPC-0001-capacity.md",
        full(
            4,
            "SRS-IPC-0001",
            "Requirement",
            parent=link("FEAT-IPC"),
            depends_on=[link("SRS-IPC-0002")],
            overrides=[link(target)],
        ),
        DESC,
    )
    assert rules(check_open(open_tree)) == expect


def test_mentions_in_field_text_resolve(open_tree: Path) -> None:
    write_item(
        open_tree,
        "spec/epics/EPIC-OS.md",
        full(1, "EPIC-OS", "Epic"),
        "<!-- field: Description -->\nSee [[TC-IPC-0001]] and [[SRS-NOPE-1]].\n",
    )
    found = check_open(open_tree)
    assert rules(found) == ["reference"] and "SRS-NOPE-1" in found[0].detail


def test_cli_reports_bad_stub_and_keeps_checking(open_tree: Path, capsys) -> None:
    literal(
        open_tree,
        f"spec/stubs/{uid(50)}.md",
        f"---\nuid: {uid(50)}\nnumber: FEAT-X\ntype: Feature\n"
        "stub: [mirror]\ntier: restricted\n---\n",
    )
    literal(
        open_tree,
        "spec/epics/EPIC-Z.md",
        f"---\nuid: {uid(51)}\nnumber: EPIC-Z\ntype: Epic\ntitle: Z\n---\n",
    )
    assert main(["check", "--open", str(open_tree)]) == 1
    out = capsys.readouterr().out
    assert f"spec/stubs/{uid(50)}.md: stub: " in out
    assert "spec/epics/EPIC-Z.md: tier: " in out


# --- second review: tier boundary, field mentions, input robustness -----------------


def test_overlay_cannot_supply_a_missing_open_parent(pair) -> None:
    """Open SRS-SEC-0001 with no parent; restricted FEAT-SEC claims it as a child."""
    open_root, restricted, coverage, items, edges = pair
    write_item(
        open_root,
        "spec/features/FEAT-SEC/SRS-SEC-0001.md",
        full(21, "SRS-SEC-0001", "Requirement"),
        DESC,
    )
    write_item(
        restricted,
        "spec/features/FEAT-SEC/feature.md",
        full(20, "FEAT-SEC", "Feature", tier="restricted", children=[link("SRS-SEC-0001")]),
        DESC,
    )
    found = check_combined(open_root, restricted, coverage)
    assert rules(found) == ["boundary", "parent"]
    assert {f.path for f in found} == {
        "restricted/spec/features/FEAT-SEC/feature.md",
        "open/spec/features/FEAT-SEC/SRS-SEC-0001.md",
    }
    assert rules(check_open(open_root)) == ["parent"]

    # The edge moved to the open end, as SRS-SEC-0001's parent: both modes pass.
    write_item(
        open_root,
        "spec/features/FEAT-SEC/SRS-SEC-0001.md",
        full(21, "SRS-SEC-0001", "Requirement", parent=link("FEAT-SEC")),
        DESC,
    )
    write_item(
        restricted,
        "spec/features/FEAT-SEC/feature.md",
        full(20, "FEAT-SEC", "Feature", tier="restricted"),
        DESC,
    )
    assert check_combined(open_root, restricted, coverage) == []
    assert check_open(open_root) == []


def test_cross_tier_edge_written_on_restricted_end_fails(pair) -> None:
    open_root, restricted, coverage, _, _ = pair
    write_srs_ipc_0001(open_root)  # drop `required_by` from the open end
    write_item(
        restricted,
        "spec/features/FEAT-SEC/SRS-SEC-0002.md",
        full(
            22,
            "SRS-SEC-0002",
            "Requirement",
            tier="restricted",
            parent=link("FEAT-SEC"),
            depends_on=[link("SRS-IPC-0001")],
        ),
        DESC,
    )
    found = check_combined(open_root, restricted, coverage)
    assert [f.rule for f in found] == ["boundary"]
    assert found[0].path == "restricted/spec/features/FEAT-SEC/SRS-SEC-0002.md"


def test_clean_combined_implies_clean_open(pair) -> None:
    open_root, restricted, coverage, items, edges = pair
    held_back_parent(open_root, coverage, items, edges)
    assert check_combined(open_root, restricted, coverage) == []
    assert check_open(open_root) == []


def test_field_mentions_ignore_attributes_but_catch_dangling_handles(open_tree: Path) -> None:
    provisional = f"NEW-{uid(7)}"
    write_item(
        open_tree,
        f"spec/features/FEAT-IPC/{provisional}.md",
        full(7, provisional, "Requirement", parent=link("FEAT-IPC")),
        DESC,
    )
    write_item(
        open_tree,
        "spec/scenarios/US-0042/SRS-IPC-0002.md",
        full(5, "SRS-IPC-0002", "Requirement", parent=link("US-0042")),
        "<!-- field: Description -->\n"
        "The call is `[[nodiscard]]` and [[nodiscard]]; it needs [[SRS-999]] and "
        f"the draft [[{provisional}]].\n",
    )
    found = check_open(open_tree)
    assert [(f.rule, f.detail) for f in found] == [
        ("reference", "field Description `[[SRS-999]]` does not resolve")
    ]


def test_cli_date_title_and_second_bad_file(open_tree: Path, capsys) -> None:
    literal(
        open_tree,
        "spec/epics/EPIC-DATE.md",
        f"---\nuid: {uid(8)}\nnumber: EPIC-DATE\ntype: Epic\ntier: open\ntitle: 2026-02-30\n"
        "---\n<!-- field: Description -->\nText.\n",
    )
    literal(
        open_tree,
        "spec/epics/EPIC-BAD.md",
        f"---\nuid: {uid(9)}\nnumber: EPIC-BAD\ntype: Epic\ntitle: x\nview: !!timestamp "
        "2026-02-30\n---\n",
    )
    assert main(["check", "--open", str(open_tree)]) == 1
    out = capsys.readouterr().out
    assert "EPIC-DATE" not in out
    assert "open/spec/epics/EPIC-BAD.md: front-matter:" in out


def malformed_coverage_rows() -> str:
    return (
        "item\t\texecution\t\n"
        "item\tNOT-A-UID\texported\t\n"
        f"item\t{uid(1).upper()}\texcluded\t\n"
        "edge\tbad\twithheld\t\n"
        f"edge\tnot_a_kind:{uid(1)}:{uid(2)}\twithheld\t\n"
        f"edge\taffects:{uid(1)}:x\twithheld\t\n"
        f"edge\taffects:{uid(1)}:{uid(1)}\texcluded\t\n"
        f"edge\t:{uid(1)}:{uid(40)}\texecution\t\n"
        f"edge\tcriterion:{uid(4)}:{uid(40)}\texecution\t\n"  # valid execution kind
        f"item\t{uid(40)}\texecution\t\n"  # valid execution item
    )


def test_coverage_keys_are_validated_line_by_line(pair) -> None:
    open_root, restricted, coverage, items, edges = pair
    clean = coverage_rows(items, edges)
    header_and_clean_lines = clean.count("\n")
    coverage.write_text(clean + malformed_coverage_rows(), encoding="utf-8")
    found = check_combined(open_root, restricted, coverage)
    assert {f.rule for f in found} == {"coverage"}
    lines = [int(f.path.rsplit(":", 1)[1]) for f in found]
    first = header_and_clean_lines + 1
    assert lines == list(range(first, first + 8))
    assert "lowercase UUIDv7" in found[0].detail
    assert "kind:from-uid:to-uid" in found[3].detail
    assert "edge kind must be one of" in found[4].detail
    assert "same uid" in found[6].detail
    assert "lowercase name" in found[7].detail


@pytest.mark.parametrize("where", ["header", "row"])
def test_undecodable_coverage_is_a_finding(pair, where: str) -> None:
    open_root, restricted, coverage, items, edges = pair
    data = coverage_rows(items, edges).encode("utf-8")
    if where == "header":
        data = b"rec\xfford" + data[len(b"record") :]
    else:
        data += b"item\t\xff\texcluded\t\n"
    coverage.write_bytes(data)
    found = check_combined(open_root, restricted, coverage)
    assert len(found) == 1 and found[0].rule == "coverage"
    expected_line = 1 if where == "header" else data.count(b"\n")
    assert found[0].path == f"{coverage}:{expected_line}"
    assert "not UTF-8" in found[0].detail
    argv = ["check", "--combined", str(open_root), str(restricted), "--coverage", str(coverage)]
    assert main(argv) == 1


def test_malformed_tsv_quoting_is_a_finding_and_not_complete(pair) -> None:
    open_root, restricted, coverage, items, edges = pair
    text = coverage_rows(items, edges)
    lines = text.splitlines()
    lines.insert(2, 'item\t"abc"def\texcluded\t')
    coverage.write_text("\n".join(lines) + "\n", encoding="utf-8")
    found = check_combined(open_root, restricted, coverage)
    assert [(f.rule, f.path) for f in found] == [("coverage", f"{coverage}:3")]
    assert "malformed TSV" in found[0].detail


# --- third review: symmetric keys, execution coverage, fences -------------------------


def test_related_edge_cannot_be_both_written_and_withheld(pair) -> None:
    open_root, restricted, coverage, items, edges = pair
    a, b = uid(2), uid(3)  # FEAT-IPC, US-0042; a sorts first
    write_item(
        open_root,
        "spec/scenarios/US-0042/story.md",
        full(3, "US-0042", "UserStory", parent=link("FEAT-IPC"), related=[link("FEAT-IPC")]),
        DESC,
    )
    text = coverage_rows(items, edges + [("related", a, b)])
    coverage.write_text(text, encoding="utf-8")
    assert check_combined(open_root, restricted, coverage) == []

    coverage.write_text(text + f"edge\trelated:{b}:{a}\twithheld\t\n", encoding="utf-8")
    found = check_combined(open_root, restricted, coverage)
    assert [(f.rule, f.detail) for f in found] == [
        ("coverage", f"edge related:{a}:{b} has 2 rows; expected one"),
        ("coverage", f"edge related:{a}:{b} is on disk but not `written` in coverage"),
    ]

    # The reversed key alone is the same edge, and matches the edge on disk.
    coverage.write_text(
        coverage_rows(items, edges) + f"edge\trelated:{b}:{a}\twritten\t\n", encoding="utf-8"
    )
    assert check_combined(open_root, restricted, coverage) == []


@pytest.mark.parametrize(
    ("other", "message"),
    [
        (uid(41), f"has no item row for {uid(41)}"),  # no item row at all
        (uid(2), "has no `execution` item at either end"),  # an exported Feature
    ],
)
def test_execution_edge_needs_an_execution_item(pair, other: str, message: str) -> None:
    open_root, restricted, coverage, items, edges = pair
    text = coverage_rows(items, edges) + f"edge\tcriterion:{uid(4)}:{other}\texecution\t\n"
    coverage.write_text(text, encoding="utf-8")
    found = check_combined(open_root, restricted, coverage)
    assert [f.rule for f in found] == ["coverage"]
    assert message in found[0].detail
    assert found[0].path == f"{coverage}:{text.count(chr(10))}"


def test_execution_row_may_follow_its_edge(pair) -> None:
    open_root, restricted, coverage, items, edges = pair
    text = (
        coverage_rows(items, edges)
        + f"edge\tcriterion:{uid(4)}:{uid(40)}\texecution\t\n"
        + f"item\t{uid(40)}\texecution\t\n"
    )
    coverage.write_text(text, encoding="utf-8")
    assert check_combined(open_root, restricted, coverage) == []


def test_withheld_edge_to_execution_item_fails(pair) -> None:
    open_root, restricted, coverage, items, edges = pair
    text = (
        coverage_rows(items, edges)
        + f"item\t{uid(40)}\texecution\t\n"
        + f"edge\taffects:{uid(4)}:{uid(40)}\twithheld\t\n"
    )
    coverage.write_text(text, encoding="utf-8")
    found = check_combined(open_root, restricted, coverage)
    assert [f.rule for f in found] == ["coverage"]
    assert "route it as `execution`" in found[0].detail
