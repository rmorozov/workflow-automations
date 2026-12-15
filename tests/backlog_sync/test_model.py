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


def test_unknown_key(tmp_path: Path) -> None:
    text = (
        f"---\nuid: {UID}\nnumber: FEAT-A\ntype: Feature\ntier: open\ntitle: A\n"
        "owner: someone\n---\n"
    )
    write(tmp_path, "spec/features/FEAT-A/feature.md", text)
    _, found = load_item(tmp_path / "spec/features/FEAT-A/feature.md", tmp_path)
    assert [f.rule for f in found] == ["schema"] and "`owner`" in found[0].detail


# Literal YAML fixtures: a Python dict cannot express these inputs.

REQ = """---
uid: {uid}
number: SRS-A-1
type: Requirement
tier: open
title: A
{extra}---
"""


def load_literal(tmp_path: Path, extra: str, body: str = "", uid: str = UID):
    path = write(
        tmp_path, "spec/features/FEAT-A/SRS-A-1.md", REQ.format(uid=uid, extra=extra) + body
    )
    return load_item(path, tmp_path)


def test_duplicate_yaml_keys_are_rejected_with_lines(tmp_path: Path) -> None:
    item, found = load_literal(tmp_path, "parent: '[[FEAT-B]]'\nparent: '[[FEAT-A]]'\n")
    assert item is None
    assert [f.rule for f in found] == ["duplicate-key"]
    assert "`parent` appears twice" in found[0].detail and "lines 6 and 7" in found[0].detail

    text = (
        f"---\nuid: {UID}\nnumber: EPIC-A\ntype: Epic\ntier: restricted\ntitle: A\n"
        "tier: open\n---\n"
    )
    path = write(tmp_path, "spec/epics/EPIC-A.md", text)
    item, found = load_item(path, tmp_path)
    assert item is None and [f.rule for f in found] == ["duplicate-key"]


def test_uppercase_uid_is_not_canonical(tmp_path: Path) -> None:
    item, found = load_literal(tmp_path, "parent: '[[FEAT-A]]'\n", uid=UID.upper())
    assert item is None and [f.rule for f in found] == ["uid"]


def test_unquoted_links_in_block_and_flow_sequences(tmp_path: Path) -> None:
    block = "parent: [[FEAT-A]]\ndepends_on:\n  - [[SRS-B-1]]\n  - [[SRS-B-2]]\n"
    item, found = load_literal(tmp_path, block)
    assert found == []
    assert [(link.key, link.target) for link in item.links] == [
        ("parent", "FEAT-A"),
        ("depends_on", "SRS-B-1"),
        ("depends_on", "SRS-B-2"),
    ]
    flow = "parent: '[[FEAT-A]]'\ndepends_on: [[SRS-B-1], [SRS-B-2]]\n"
    item2, found = load_literal(tmp_path, flow)
    assert found == [] and [link.target for link in item2.links] == [
        link.target for link in item.links
    ]
    quoted = "parent: '[[FEAT-A]]'\ndepends_on:\n  - '[[SRS-B-1]]'\n  - '[[SRS-B-2]]'\n"
    item3, found = load_literal(tmp_path, quoted)
    assert found == [] and [link.target for link in item3.links] == [
        link.target for link in item.links
    ]


def test_invalid_stub_value_is_a_finding_not_a_crash(tmp_path: Path) -> None:
    text = (
        f"---\nuid: {UID}\nnumber: FEAT-X\ntype: Feature\nstub: [mirror]\ntier: restricted\n---\n"
    )
    path = write(tmp_path, f"spec/stubs/{UID}.md", text)
    item, found = load_item(path, tmp_path)
    assert item is None and [f.rule for f in found] == ["stub"]


def test_non_string_keys_are_a_finding(tmp_path: Path) -> None:
    item, found = load_literal(tmp_path, "parent: '[[FEAT-A]]'\n1: x\n")
    assert item is None and [f.rule for f in found] == ["schema"]


def test_composition_and_text_references_are_collected(tmp_path: Path) -> None:
    extra = "parent: '[[FEAT-A]]'\noverrides: ['[[SRS-P-1]]']\nimplements: [[SRS-P-2]]\n"
    body = "<!-- field: Description -->\nSee [[SRS-P-3]].\n"
    item, found = load_literal(tmp_path, extra, body)
    assert found == []
    assert [(r.key, r.target) for r in item.refs] == [
        ("overrides", "SRS-P-1"),
        ("implements", "SRS-P-2"),
        ("field Description", "SRS-P-3"),
    ]
    assert all(link.key == "parent" for link in item.links)  # references are not edges


def test_field_mentions_are_item_handles_outside_code(tmp_path: Path) -> None:
    provisional = f"NEW-{UID}"
    body = (
        "<!-- field: Description -->\n"
        "Return values carry `[[nodiscard]]`; plain [[nodiscard]] and [[fallthrough]] too.\n"
        f"Waits for [[SRS-999]] and the draft [[{provisional}]].\n"
        "Quoted example: `[[SRS-QUOTED-1]]`.\n"
        "```cpp\n"
        "[[nodiscard]] int f(); // [[SRS-IN-FENCE-1]]\n"
        "```\n"
    )
    item, found = load_literal(tmp_path, "parent: '[[FEAT-A]]'\n", body)
    assert found == []
    assert [r.target for r in item.refs] == ["SRS-999", provisional]


def test_front_matter_links_stay_strict(tmp_path: Path) -> None:
    item, found = load_literal(tmp_path, "parent: '[[FEAT-A]]'\naffects: ['[[nodiscard]]']\n")
    assert [link.target for link in item.links] == ["FEAT-A", "nodiscard"]  # resolved later


def test_date_like_scalars_are_strings(tmp_path: Path) -> None:
    item, found = load_literal(tmp_path, "parent: '[[FEAT-A]]'\napplies_to: [2026-02-30]\n")
    assert found == [] and item.meta["applies_to"] == ["2026-02-30"]
    text = REQ.format(uid=UID, extra="").replace("title: A", "title: 2026-02-30")
    path = write(tmp_path, "spec/features/FEAT-A/SRS-A-1.md", text)
    item, found = load_item(path, tmp_path)
    assert item is not None and item.meta["title"] == "2026-02-30"


def test_constructor_errors_are_findings(tmp_path: Path) -> None:
    item, found = load_literal(tmp_path, "parent: '[[FEAT-A]]'\nview: !!timestamp 2026-02-30\n")
    assert item is None and [f.rule for f in found] == ["front-matter"]
    assert "day is out of range" in found[0].detail


def test_fence_closes_only_on_a_bare_fence_line() -> None:
    from workflow_automations.backlog_sync.model import field_mentions

    # CommonMark 4.5: a closing fence has only whitespace after it, so "```python"
    # inside a ```md example is content, and the link after the real closer counts.
    text = "```md\n```python\n[[SRS-1]]\n```\nSee [[SRS-2]]\n"
    assert field_mentions(text) == ["SRS-2"]
    assert field_mentions("~~~\n```\n[[SRS-1]]\n~~~  \n[[SRS-2]]") == ["SRS-2"]
    assert field_mentions("````\n```\n[[SRS-1]]\n````\n[[SRS-2]]") == ["SRS-2"]


def test_inline_code_span_may_wrap_lines() -> None:
    from workflow_automations.backlog_sync.model import field_mentions

    text = "Write `the link\n[[SRS-QUOTED-1]] form` like this, then [[SRS-2]].\n"
    assert field_mentions(text) == ["SRS-2"]
    # A blank line ends the paragraph: an unclosed backtick does not hide later links.
    assert field_mentions("A stray ` here.\n\nSee [[SRS-3]] and `x`.") == ["SRS-3"]
