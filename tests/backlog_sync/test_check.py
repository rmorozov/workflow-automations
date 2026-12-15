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
    write_item(
        root,
        "spec/features/FEAT-IPC/SRS-IPC-0001-capacity.md",
        full(
            4,
            "SRS-IPC-0001",
            "Requirement",
            parent=link("FEAT-IPC"),
            depends_on=[link("SRS-IPC-0002")],
        ),
        DESC + "<!-- field: AcceptanceCriteria -->\n- AC-1: rejects a send when full.\n",
    )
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


@pytest.fixture
def pair(tmp_path: Path):
    """Open tree with a mirror stub; restricted tree holding that Feature and an SRS.

    The restricted SRS links to an open SRS (restricted -> open).
    """
    open_root = tmp_path / "open"
    clean_open(open_root)
    restricted = tmp_path / "restricted"
    write_item(
        open_root,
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
        open_root,
        "spec/features/FEAT-SEC/SRS-SEC-0001.md",
        full(21, "SRS-SEC-0001", "Requirement", parent=link("FEAT-SEC")),
        DESC,
    )
    write_item(
        restricted,
        "spec/features/FEAT-SEC/feature.md",
        full(20, "FEAT-SEC", "Feature", tier="restricted", parent=link("EPIC-OS")),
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
            depends_on=[link("SRS-IPC-0001")],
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
    coverage = tmp_path / "coverage.tsv"
    coverage.write_text(coverage_rows(items, edges), encoding="utf-8")
    return open_root, restricted, coverage, items, edges


def test_combined_restricted_links_to_open_passes(pair, capsys) -> None:
    open_root, restricted, coverage, _, _ = pair
    assert check_combined(open_root, restricted, coverage) == []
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
    assert [f.rule for f in found] == ["coverage"]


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
    # Open SRS-IPC-0001 affects restricted SRS-SEC-0002 with no stub in the open tree.
    write_item(
        open_root,
        "spec/features/FEAT-IPC/SRS-IPC-0001-capacity.md",
        full(
            4,
            "SRS-IPC-0001",
            "Requirement",
            parent=link("FEAT-IPC"),
            depends_on=[link("SRS-IPC-0002")],
            affects=[link("SRS-SEC-0002")],
        ),
        DESC,
    )
    edges.append(("affects", uid(4), uid(22)))
    coverage.write_text(coverage_rows(items, edges), encoding="utf-8")
    found = check_combined(open_root, restricted, coverage)
    assert [f.rule for f in found] == ["open-link"]
    assert "SRS-SEC-0002" in found[0].detail

    # Repaired: a mirror stub for the target in the open tree.
    write_item(
        open_root,
        f"spec/stubs/{uid(22)}.md",
        {
            "uid": uid(22),
            "number": "SRS-SEC-0002",
            "type": "Requirement",
            "stub": "mirror",
            "tier": "restricted",
        },
    )
    items[uid(22)] = "mirror"
    coverage.write_text(coverage_rows(items, edges), encoding="utf-8")
    assert check_combined(open_root, restricted, coverage) == []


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
