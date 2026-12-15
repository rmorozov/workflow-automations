"""Item file parsing: front matter, links, field sections and stubs (BS-001)."""

from __future__ import annotations

from pathlib import Path

from workflow_automations.backlog_sync.model import (
    load_item,
    parse_fields,
    parse_links,
    split_front_matter,
    valid_number,
)

UID = "0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b11"


def write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_front_matter_split() -> None:
    assert split_front_matter("---\na: 1\n---\nbody\n") == ("a: 1\n", "body\n")
    assert split_front_matter("no front matter") is None
    assert split_front_matter("---\na: 1\n") is None


def test_links_accept_quoted_and_unquoted_forms() -> None:
    assert parse_links("parent", "[[FEAT-A]]") == (["FEAT-A"], None)
    assert parse_links("parent", [["FEAT-A"]]) == (["FEAT-A"], None)  # unquoted [[FEAT-A]]
    assert parse_links("depends_on", ["[[SRS-A-1]]", ["SRS-A-2"]]) == (["SRS-A-1", "SRS-A-2"], None)
    assert parse_links("depends_on", "[[SRS-A-1]]")[1] is not None  # a list key needs a list
    assert parse_links("parent", "FEAT-A")[1] is not None


def test_fields_keep_absent_and_empty_apart() -> None:
    fields, errors = parse_fields(
        "<!-- field: Description -->\nText.\n<!-- field: AcceptanceCriteria -->\n"
    )
    assert errors == []
    assert fields == {"Description": "Text.", "AcceptanceCriteria": ""}
    fields, _ = parse_fields("<!-- field: Description -->\nText.\n")
    assert "AcceptanceCriteria" not in fields


def test_escaped_marker_is_field_text() -> None:
    body = "<!-- field: Description -->\n\\<!-- field: AcceptanceCriteria -->\n"
    fields, errors = parse_fields(body)
    assert errors == []
    assert fields == {"Description": "<!-- field: AcceptanceCriteria -->"}


def test_field_errors() -> None:
    _, errors = parse_fields("stray text\n<!-- field: Description -->\n")
    assert any("outside any field" in e for e in errors)
    _, errors = parse_fields("<!-- field:Description -->\n")
    assert any("malformed" in e for e in errors)
    _, errors = parse_fields("<!-- field: Description -->\n<!-- field: Description -->\n")
    assert any("twice" in e for e in errors)


def test_provisional_number_is_the_full_uid() -> None:
    assert valid_number(f"NEW-{UID}", UID)
    assert not valid_number(f"NEW-{UID[:8]}", UID)
    assert valid_number("SRS-IPC-0412")
    assert not valid_number("srs-1")


def test_uid_must_be_uuid7(tmp_path: Path) -> None:
    v4 = "0193a5f2-7c1e-4b3a-9d40-2f6e1c8a4b11"
    write(
        tmp_path,
        "spec/epics/EPIC-A.md",
        f"---\nuid: {v4}\nnumber: EPIC-A\ntype: Epic\ntier: open\ntitle: A\n---\n",
    )
    item, found = load_item(tmp_path / "spec/epics/EPIC-A.md", tmp_path)
    assert item is None
    assert [f.rule for f in found] == ["uid"]


def test_stub_rules(tmp_path: Path) -> None:
    good = f"---\nuid: {UID}\nnumber: FEAT-X\ntype: Feature\nstub: mirror\ntier: restricted\n---\n"
    write(tmp_path, f"spec/stubs/{UID}.md", good)
    item, found = load_item(tmp_path / f"spec/stubs/{UID}.md", tmp_path)
    assert found == [] and item is not None and item.stub == "mirror"

    bad = good.replace("tier: restricted\n", "tier: withheld\nparent: '[[EPIC-A]]'\n")
    write(tmp_path, "spec/features/FEAT-X/stub.md", bad + "Secret text\n")
    _, found = load_item(tmp_path / "spec/features/FEAT-X/stub.md", tmp_path)
    rules = sorted(f.rule for f in found)
    assert rules == ["layout", "stub", "stub", "stub"]  # tier, parent key, body text; path


def test_withheld_tier_only_on_reference_stub(tmp_path: Path) -> None:
    text = f"---\nuid: {UID}\nnumber: EPIC-A\ntype: Epic\ntier: withheld\ntitle: A\n---\n"
    write(tmp_path, "spec/epics/EPIC-A.md", text)
    _, found = load_item(tmp_path / "spec/epics/EPIC-A.md", tmp_path)
    assert [f.rule for f in found] == ["tier"]


def test_unknown_key_and_tests_only_on_test_case(tmp_path: Path) -> None:
    text = (
        f"---\nuid: {UID}\nnumber: FEAT-A\ntype: Feature\ntier: open\ntitle: A\n"
        "owner: someone\ntests: ['[[SRS-A-1]]']\n---\n"
    )
    write(tmp_path, "spec/features/FEAT-A/feature.md", text)
    _, found = load_item(tmp_path / "spec/features/FEAT-A/feature.md", tmp_path)
    details = " | ".join(f.detail for f in found)
    assert "`owner`" in details and "only a TestCase" in details
