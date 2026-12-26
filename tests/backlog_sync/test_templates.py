"""backlog-sync readiness: versioned templates and the gap report (BS-014).

Every item here is a literal Markdown file with YAML front matter, written exactly as
an author would, so a parser case is visible as the text it parses.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from workflow_automations.backlog_sync.cli import main
from workflow_automations.backlog_sync.templates import (
    TEMPLATES,
    criteria_of,
    default_template,
    readiness,
    sections_of,
    untested,
)

UID_A = "0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b11"
UID_B = "0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b12"
SRS_PATH = "spec/features/FEAT-IPC-PORTS/SRS-IPC-0412.md"


def write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def rules(findings) -> list[str]:
    return [f.rule for f in findings]


READY_SRS = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b11
number: SRS-IPC-0412
type: Requirement
parent: "[[FEAT-IPC-PORTS]]"
tier: open
template: srs-ready@1
title: Port capacity
---

<!-- field: Description -->
## Scope
Kernel IPC ports, all products that include `kernel.ipc.ports`.

## Preconditions
A port exists and the sender holds a send right.

## Behaviour
A port queue holds at most `PORT_MAX_MSGS` messages.

### Normal send
The message is enqueued.

## Failure cases
A send to a full port fails with `E_PORT_FULL`.

<!-- field: AcceptanceCriteria -->
- AC-1: A send to a full port fails with `E_PORT_FULL` without blocking the sender.
- AC-2: A send to a port with free capacity succeeds and enqueues one message.

## Verification
- Test case [[TC-IPC-0981]], run on every build.
"""


def test_complete_ready_srs_has_no_gaps(tmp_path: Path) -> None:
    write(tmp_path, SRS_PATH, READY_SRS)
    assert readiness(tmp_path) == []


IMPORTED_SRS = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b11
number: SRS-IPC-0412
type: Requirement
parent: "[[FEAT-IPC-PORTS]]"
tier: open
title: Port capacity
---
<!-- field: Description -->
A port queue holds at most 64 messages. A send to a full port fails.

<!-- field: AcceptanceCriteria -->
The sender is never blocked.
"""


def test_imported_srs_without_headings_gets_a_gap_report_and_stays_unchanged(
    tmp_path: Path,
) -> None:
    path = write(tmp_path, SRS_PATH, IMPORTED_SRS)
    before = (path.read_bytes(), path.stat().st_mtime_ns)
    findings = readiness(tmp_path)
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before
    assert [str(f) for f in findings] == [
        f"{SRS_PATH}: missing-section: srs-ready@1 (default for Requirement) needs "
        f'"Scope" in Description',
        f"{SRS_PATH}: missing-section: srs-ready@1 (default for Requirement) needs "
        f'"Trigger" or "Preconditions" in Description',
        f"{SRS_PATH}: missing-section: srs-ready@1 (default for Requirement) needs "
        f'"Behaviour" or "Behavior" or "Observable behaviour" or "Observable behavior" '
        f"in Description",
        f"{SRS_PATH}: missing-section: srs-ready@1 (default for Requirement) needs "
        f'"Failure cases" or "Failures" or "Error cases" in Description',
        f"{SRS_PATH}: missing-section: srs-ready@1 (default for Requirement) needs "
        f'"Verification" or "Verification method" in AcceptanceCriteria',
        f"{SRS_PATH}: criterion-id: srs-ready@1 (default for Requirement) needs criteria "
        f"with IDs AC-<n>: in AcceptanceCriteria",
    ]
    # The CLI is just as read-only and exits 1 with gaps.
    assert main(["readiness", str(tmp_path)]) == 1
    assert (path.read_bytes(), path.stat().st_mtime_ns) == before


def test_ready_srs_missing_failure_cases_is_reported(tmp_path: Path) -> None:
    text = READY_SRS.replace(
        "## Failure cases\nA send to a full port fails with `E_PORT_FULL`.\n\n", ""
    )
    assert "Failure cases" not in text
    write(tmp_path, SRS_PATH, text)
    findings = readiness(tmp_path)
    assert rules(findings) == ["missing-section"]
    assert '"Failure cases"' in findings[0].detail and "in Description" in findings[0].detail


CONTRACT_SRS = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b11
number: SRS-IPC-0412
type: Requirement
parent: "[[FEAT-IPC-PORTS]]"
contract: true
{idl}tier: open
template: srs-ready@1
title: Port capacity
---
<!-- field: Description -->
## Scope
Kernel IPC ports.

## Trigger
A client calls `Port.Send`.

## Behaviour
The message is enqueued.

## Failure cases
`E_PORT_FULL` when full.
{compat}
<!-- field: AcceptanceCriteria -->
- AC-1: A send to a full port fails with `E_PORT_FULL`.

## Verification
Unit test of the port queue.
"""
COMPAT = "\n## Compatibility\nAdding error codes is a minor change; removing one is major.\n"


def test_contract_srs_without_affected_idl_is_reported(tmp_path: Path) -> None:
    write(tmp_path, SRS_PATH, CONTRACT_SRS.format(idl="", compat=COMPAT))
    findings = readiness(tmp_path)
    assert rules(findings) == ["affected-idl"]

    write(tmp_path, SRS_PATH, CONTRACT_SRS.format(idl="idl: []\n", compat=COMPAT))
    assert rules(readiness(tmp_path)) == ["affected-idl"]

    write(tmp_path, SRS_PATH, CONTRACT_SRS.format(idl="idl: ['  ']\n", compat=COMPAT))
    assert rules(readiness(tmp_path)) == ["affected-idl"]

    idl = "idl: [ipc/ports.idl#Port.Send]\n"
    write(tmp_path, SRS_PATH, CONTRACT_SRS.format(idl=idl, compat=COMPAT))
    assert readiness(tmp_path) == []


def test_contract_srs_needs_compatibility_but_a_plain_srs_does_not(tmp_path: Path) -> None:
    idl = "idl: [ipc/ports.idl#Port.Send]\n"
    write(tmp_path, SRS_PATH, CONTRACT_SRS.format(idl=idl, compat=""))
    findings = readiness(tmp_path)
    assert rules(findings) == ["missing-section"] and '"Compatibility"' in findings[0].detail

    plain = CONTRACT_SRS.format(idl="", compat="").replace("contract: true\n", "")
    write(tmp_path, SRS_PATH, plain)
    assert readiness(tmp_path) == []

    no = CONTRACT_SRS.format(idl="", compat="").replace("contract: true", "contract: false")
    write(tmp_path, SRS_PATH, no)
    assert readiness(tmp_path) == []


INTAKE_SRS = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b11
number: SRS-IPC-0412
type: Requirement
parent: "[[FEAT-IPC-PORTS]]"
contract: true
tier: open
template: srs-intake@1
title: Port capacity
---
<!-- field: Description -->
## Scope
TBD: which products include ports.

## Behaviour
Unknown. The queue limit is an open question for the kernel team.

<!-- field: AcceptanceCriteria -->
"""


def test_intake_item_with_unknowns_passes(tmp_path: Path) -> None:
    write(tmp_path, SRS_PATH, INTAKE_SRS)
    assert readiness(tmp_path) == []
    # The same text claiming ready reports what is still open.
    write(tmp_path, SRS_PATH, INTAKE_SRS.replace("srs-intake@1", "srs-ready@1"))
    found = readiness(tmp_path)
    assert rules(found).count("unknown") == 2
    assert "affected-idl" in rules(found) and "criterion-id" in rules(found)


def test_intake_still_needs_scope_and_behaviour_headings(tmp_path: Path) -> None:
    text = INTAKE_SRS.replace("## Behaviour\n", "")
    write(tmp_path, SRS_PATH, text)
    findings = readiness(tmp_path)
    assert rules(findings) == ["missing-section"]
    assert "srs-intake@1 needs" in findings[0].detail and '"Behaviour"' in findings[0].detail


def test_placeholders_only_at_the_start_of_a_section(tmp_path: Path) -> None:
    text = READY_SRS.replace(
        "A send to a full port fails with `E_PORT_FULL`.", "Unknown errors are logged."
    )
    write(tmp_path, SRS_PATH, text)
    assert readiness(tmp_path) == []
    for placeholder in (
        "TBD",
        "todo",
        "??",
        "Unknown: depends on HW",
        "TBA (Q3)",
        "",
        "TBD, pending review",
        "TODO!",
        "Unknown!",
    ):
        text = READY_SRS.replace("A send to a full port fails with `E_PORT_FULL`.", placeholder)
        write(tmp_path, SRS_PATH, text)
        found = readiness(tmp_path)
        assert rules(found) == ["unknown"], placeholder
        assert "Failure cases in Description is empty or TBD" in found[0].detail


def test_a_code_block_counts_as_content_and_its_headings_do_not_count(tmp_path: Path) -> None:
    text = READY_SRS.replace(
        "A send to a full port fails with `E_PORT_FULL`.\n",
        "```c\n## Scope\nint e = E_PORT_FULL;\n```\n",
    ).replace("## Scope\nKernel IPC ports, all products that include `kernel.ipc.ports`.\n\n", "")
    write(tmp_path, SRS_PATH, text)
    findings = readiness(tmp_path)
    assert rules(findings) == ["missing-section"] and '"Scope"' in findings[0].detail


def test_heading_in_the_wrong_field_is_named(tmp_path: Path) -> None:
    text = READY_SRS.replace(
        "## Verification\n- Test case [[TC-IPC-0981]], run on every build.\n", ""
    ).replace("## Failure cases\n", "## Verification\nOn every build.\n\n## Failure cases\n")
    write(tmp_path, SRS_PATH, text)
    findings = readiness(tmp_path)
    assert rules(findings) == ["missing-section"]
    assert findings[0].detail.endswith("in AcceptanceCriteria (found in Description)")


def test_heading_forms() -> None:
    sections = sections_of(
        "Intro.\n# Scope:\nA\n##   failure   CASES ##\nB\n### Sub\nC\n"
        "## Next\n    ## Indented code\n"
    )
    assert sections[""] == ["Intro."]
    assert sections["scope"][:1] == ["A"]
    assert sections["failure cases"] == ["B", "### Sub", "C"]
    assert "indented code" not in sections  # four spaces is not a heading
    assert "#notaheading" not in sections_of("#NotAHeading\n")


def test_criteria_ids_parsing() -> None:
    text = (
        "- AC-1: First,\n  continued.\n"
        "  - nested detail, not a criterion\n"
        "* AC-2: Second.\n"
        "1. AC-3: Third.\n"
        "- AC-01: leading zero\n"
        "- AC2: missing dash\n"
        "- Plain bullet\n"
        "- AC-4 no colon\n"
        "```\n- AC-9: in code\n```\n"
        "## Verification\n- not a criterion\n"
        "## Notes\n- AC-5: after Verification, still a criterion\n"
    )
    criteria, bad = criteria_of(text)
    assert [(c.id, c.text) for c in criteria] == [
        ("AC-1", "First, continued. - nested detail, not a criterion"),
        ("AC-2", "Second."),
        ("AC-3", "Third."),
        ("AC-5", "after Verification, still a criterion"),
    ]
    assert [line for line, _ in bad] == [6, 7, 8, 9]


def test_criterion_id_findings(tmp_path: Path) -> None:
    text = READY_SRS.replace(
        "- AC-2: A send", "- AC-1: Again.\n- AC-02: Zero padded.\n- Missing.\n- AC-3: A send"
    )
    write(tmp_path, SRS_PATH, text)
    details = [f.detail for f in readiness(tmp_path)]
    assert any("malformed criterion ID" in d and "AC-02" in d for d in details)
    assert any("no criterion ID" in d and "Missing." in d for d in details)
    assert any("AC-1 appears twice (AcceptanceCriteria lines 1 and 2)" in d for d in details)
    assert len(details) == 3


def renumber_case(tmp_path: Path, new_criteria: str) -> list:
    base, head = tmp_path / "base", tmp_path / "head"
    write(base, SRS_PATH, READY_SRS)
    old = (
        "- AC-1: A send to a full port fails with `E_PORT_FULL` without blocking the sender.\n"
        "- AC-2: A send to a port with free capacity succeeds and enqueues one message.\n"
    )
    assert old in READY_SRS
    write(head, SRS_PATH, READY_SRS.replace(old, new_criteria))
    return readiness(head, base)


def test_renumbering_ac2_to_ac3_between_revisions_is_reported(tmp_path: Path) -> None:
    findings = renumber_case(
        tmp_path,
        "- AC-1: A send to a full port fails with `E_PORT_FULL` without blocking the sender.\n"
        "- AC-3: A send to a port with free capacity succeeds and enqueues one message.\n",
    )
    assert [str(f) for f in findings] == [
        f"{SRS_PATH}: criterion-renumbered: AC-2 is now AC-3 (AcceptanceCriteria line 2); "
        "criterion IDs are never renumbered"
    ]
    # Without --base nothing is compared, and the CLI reports the same through --base.
    assert readiness(tmp_path / "head") == []
    assert main(["readiness", str(tmp_path / "head"), "--base", str(tmp_path / "base")]) == 1
    assert main(["readiness", str(tmp_path / "base"), "--base", str(tmp_path / "base")]) == 0


def test_renumbering_with_a_typo_fix_and_a_swap_are_reported(tmp_path: Path) -> None:
    findings = renumber_case(
        tmp_path,
        "- AC-1: A send to a full port fails with `E_PORT_FULL` without blocking the sender.\n"
        "- AC-3: A send to a port with free capacity succeeds and enqueues one mesage.\n",
    )
    assert rules(findings) == ["criterion-renumbered"]
    swapped = renumber_case(
        tmp_path,
        "- AC-2: A send to a full port fails with `E_PORT_FULL` without blocking the sender.\n"
        "- AC-1: A send to a port with free capacity succeeds and enqueues one message.\n",
    )
    assert [f.detail.split(" (")[0] for f in swapped] == ["AC-1 is now AC-2", "AC-2 is now AC-1"]


def test_retiring_rewording_and_adding_criteria_are_not_renumbering(tmp_path: Path) -> None:
    assert (
        renumber_case(
            tmp_path,
            "- AC-1: A send to a full port fails with `E_PORT_FULL` without blocking the "
            "sender.\n"
            "- AC-3: A receive from an empty port blocks until a message arrives.\n",
        )
        == []
    )
    assert (
        renumber_case(
            tmp_path,
            "- AC-1: A send to a full port returns `E_AGAIN` and the sender may retry.\n"
            "- AC-2: A send to a port with free capacity succeeds and enqueues one message.\n"
            "- AC-3: Capacity is reported by `Port.Stat`.\n",
        )
        == []
    )


def test_renumbering_is_matched_by_uid_not_path(tmp_path: Path) -> None:
    base, head = tmp_path / "base", tmp_path / "head"
    write(base, SRS_PATH, READY_SRS)
    moved = READY_SRS.replace("- AC-2:", "- AC-7:")
    write(head, "spec/scenarios/US-IPC-1/SRS-IPC-0412.md", moved)
    assert rules(readiness(head, base)) == ["criterion-renumbered"]
    write(head, "spec/scenarios/US-IPC-1/SRS-IPC-0412.md", moved.replace(UID_A, UID_B))
    assert readiness(head, base) == []  # another item: nothing to compare


def test_template_claims(tmp_path: Path) -> None:
    for claim, expected in (
        ("srs-ready@9", "unknown template srs-ready@9; known: srs-ready@1"),
        ("srs-ready", "`template` must look like srs-ready@1, got 'srs-ready'"),
        ("srs-draft@1", "`template` must look like srs-ready@1, got 'srs-draft@1'"),
        ("tc-ready@1", "tc-ready@1 is a TestCase template, not Requirement"),
    ):
        write(tmp_path, SRS_PATH, READY_SRS.replace("srs-ready@1", claim))
        findings = readiness(tmp_path)
        assert [(f.rule, f.detail) for f in findings] == [("template", expected)], claim


def test_every_type_has_a_versioned_intake_and_ready_template() -> None:
    for item_type in ("Epic", "Feature", "UserStory", "Requirement", "TestCase"):
        maturities = {t.maturity for t in TEMPLATES.values() if t.type == item_type}
        assert maturities == {"intake", "ready"}
        assert default_template(item_type).maturity == "ready"
    assert all(name.endswith("@1") for name in TEMPLATES)


TEST_CASE = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b12
number: TC-IPC-0981
type: TestCase
tests: ["[[SRS-IPC-0412]]"]
tier: open
title: Full port rejects a send
---
<!-- field: Description -->
Fill a port, then send once more.
<!-- field: Steps -->
{steps}
"""

FEATURE = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b13
number: FEAT-IPC-PORTS
type: Feature
tier: open
title: IPC ports
---
<!-- field: Description -->
Ports for message passing.
<!-- field: AcceptanceCriteria -->
- Ports exist.
"""

STUB = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b14
number: SRS-IPC-0999
type: Requirement
stub: reference
tier: withheld
---
"""


def test_other_types_stubs_and_unparsed_files(tmp_path: Path) -> None:
    write(tmp_path, "test-cases/TC-IPC-0981.md", TEST_CASE.format(steps="1. Fill.\n2. Send."))
    write(tmp_path, "spec/features/FEAT-IPC-PORTS/feature.md", FEATURE)
    write(tmp_path, "spec/stubs/0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b14.md", STUB)
    write(tmp_path, "spec/features/FEAT-IPC-PORTS/broken.md", "no front matter\n")
    write(tmp_path, "spec/elements/kernel.ipc.ports.md", "generated, not an item\n")
    findings = readiness(tmp_path)
    assert [(f.path, f.rule) for f in findings] == [
        ("spec/features/FEAT-IPC-PORTS/broken.md", "unparsed"),
        ("spec/features/FEAT-IPC-PORTS/feature.md", "criterion-id"),
    ]
    write(tmp_path, "test-cases/TC-IPC-0981.md", TEST_CASE.format(steps="TBD"))
    assert ("test-cases/TC-IPC-0981.md", "unknown") in [
        (f.path, f.rule) for f in readiness(tmp_path)
    ]


def test_cli_usage_errors(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["readiness", str(tmp_path / "missing")])
    assert exc.value.code == 2
    with pytest.raises(SystemExit) as exc:
        main(["readiness", str(tmp_path), "--base", str(tmp_path / "missing")])
    assert exc.value.code == 2
    assert main(["readiness", str(tmp_path)]) == 0
    assert capsys.readouterr().err.endswith("0 gaps\n")


AC1 = "- AC-1: A send to a full port fails with `E_PORT_FULL` without blocking the sender.\n"
AC2 = "- AC-2: A send to a port with free capacity succeeds and enqueues one message.\n"


@pytest.mark.parametrize(
    ("entry", "line"),
    [
        ("- AC-3:\n", 3),
        ("- AC-3: TBD\n", 3),
        ("- AC-3: Unknown.\n", 3),
        ("- AC-3:   \n", 3),
        ("- AC-3: TBD, pending review\n", 3),
        ("- AC-3: TODO!\n", 3),
        ("- AC-3: TODO write this\n", 3),
        ("- AC-3: Unknown, ask the HW team\n", 3),
        ("- AC-3: unknown!\n", 3),
        ("- AC-3: ?? which limit\n", 3),
    ],
)
def test_empty_or_tbd_ready_criterion_is_a_gap(tmp_path: Path, entry: str, line: int) -> None:
    write(tmp_path, SRS_PATH, READY_SRS.replace(AC2, AC2 + entry))
    findings = readiness(tmp_path)
    assert [(f.rule, f.detail) for f in findings] == [
        ("unknown", f"srs-ready@1: AC-3 in AcceptanceCriteria (line {line}) is empty or TBD")
    ]


@pytest.mark.parametrize(
    "prose",
    [
        "Unknown errors are logged.",
        "Unknown senders are rejected with `E_PERM`.",
        "Todos are not ports.",
        "TBDX is a register name.",
    ],
)
def test_prose_starting_like_a_placeholder_is_content(tmp_path: Path, prose: str) -> None:
    write(tmp_path, SRS_PATH, READY_SRS.replace(AC2, AC2 + f"- AC-3: {prose}\n"))
    assert readiness(tmp_path) == []


def test_criterion_body_on_a_continuation_line_is_content(tmp_path: Path) -> None:
    entry = "- AC-3:\n  A send to a closed port fails with `E_PORT_CLOSED`.\n"
    write(tmp_path, SRS_PATH, READY_SRS.replace(AC2, AC2 + entry))
    assert readiness(tmp_path) == []
    # A continuation that is itself a placeholder is still one.
    write(tmp_path, SRS_PATH, READY_SRS.replace(AC2, AC2 + "- AC-3:\n  TBD\n"))
    assert rules(readiness(tmp_path)) == ["unknown"]


def test_intake_allows_empty_and_tbd_criteria(tmp_path: Path) -> None:
    text = INTAKE_SRS + "- AC-1:\n- AC-2: TBD\n"
    write(tmp_path, SRS_PATH, text)
    assert readiness(tmp_path) == []


TWO = "- AC-3: A send to a port with free capacity succeeds and enqueues two messages.\n"


def test_adding_a_similar_criterion_is_not_renumbering(tmp_path: Path) -> None:
    # Review case: AC-2 kept verbatim, AC-3 appended with a near-identical sentence.
    assert renumber_case(tmp_path, AC1 + AC2 + TWO) == []
    # The same addition placed before the kept criterion.
    assert renumber_case(tmp_path, AC1 + TWO + AC2) == []


def test_similar_addition_alongside_a_move_typo_fix_and_swap(tmp_path: Path) -> None:
    def details(new_criteria: str) -> list[str]:
        return [f.detail.split(" (")[0] for f in renumber_case(tmp_path, new_criteria)]

    # Real move: AC-2's text now sits under AC-4, and a similar AC-3 is added.
    moved = AC2.replace("AC-2", "AC-4")
    assert details(AC1 + TWO + moved) == ["AC-2 is now AC-4"]
    # Move with a typo fix, next to the similar addition.
    typo = moved.replace("message", "mesage")
    assert details(AC1 + TWO + typo) == ["AC-2 is now AC-4"]
    # Swap of AC-1 and AC-2 with the similar addition kept.
    swap = AC1.replace("AC-1", "AC-2") + AC2.replace("AC-2", "AC-1") + TWO
    assert details(swap) == ["AC-1 is now AC-2", "AC-2 is now AC-1"]
    # A kept criterion with a typo fix plus the similar addition: nothing moved.
    assert details(AC1 + AC2.replace("message", "mesage") + TWO) == []


def test_identical_text_under_another_id_beats_a_similar_same_id(tmp_path: Path) -> None:
    # Two similar criteria swap IDs: the exact cross matches win over the similar same-ID pairs.
    base, head = tmp_path / "base", tmp_path / "head"
    one = "- AC-1: A send of one message to a free port succeeds.\n"
    two = "- AC-2: A send of two messages to a free port succeeds.\n"
    write(base, SRS_PATH, READY_SRS.replace(AC1 + AC2, one + two))
    swapped = one.replace("AC-1", "AC-2") + two.replace("AC-2", "AC-1")
    write(head, SRS_PATH, READY_SRS.replace(AC1 + AC2, swapped))
    found = [f.detail.split(" (")[0] for f in readiness(head, base)]
    assert found == ["AC-1 is now AC-2", "AC-2 is now AC-1"]


def test_unparsed_base_file_makes_the_comparison_visibly_incomplete(tmp_path: Path) -> None:
    base, head = tmp_path / "base", tmp_path / "head"
    write(base, SRS_PATH, READY_SRS)
    write(head, SRS_PATH, READY_SRS.replace("- AC-2:", "- AC-7:"))
    assert rules(readiness(head, base)) == ["criterion-renumbered"]
    # Break only the base front matter: the candidate is valid and repairs it.
    broken = READY_SRS.replace("title: Port capacity", "title: [broken")
    write(base, SRS_PATH, broken)
    assert rules(readiness(base)) == ["unparsed"]
    for candidate in (READY_SRS, READY_SRS.replace("- AC-2:", "- AC-7:")):
        write(head, SRS_PATH, candidate)
        findings = readiness(head, base)
        assert [(f.path, f.rule) for f in findings] == [(f"base/{SRS_PATH}", "unparsed")]
        assert "criterion IDs not compared" in findings[0].detail
        assert main(["readiness", str(head), "--base", str(base)]) == 1


# BS-025: ready SRS without a test case, as advice.

SRS_2_PATH = "spec/features/FEAT-IPC-PORTS/SRS-IPC-0413.md"
READY_SRS_2 = READY_SRS.replace(UID_A, "0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b21").replace(
    "number: SRS-IPC-0412", "number: SRS-IPC-0413"
)
SRS_AT_INTAKE = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b22
number: SRS-IPC-0414
type: Requirement
parent: "[[FEAT-IPC-PORTS]]"
tier: open
template: srs-intake@1
title: Port priorities
---

<!-- field: Description -->
## Scope
Kernel IPC ports.

## Behaviour
TBD
"""
TC_PATH = "test-cases/TC-IPC-0981.md"
TC_STUB = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b23
number: TC-IPC-0990
type: TestCase
stub: mirror
tier: restricted
---
"""


def with_tested_by(text: str, *numbers: str) -> str:
    refs = ", ".join(f'"[[{n}]]"' for n in numbers)
    return text.replace("tier: open\n", f"tier: open\ntested_by: [{refs}]\n", 1)


def advice(root: Path) -> list[tuple[str, str]]:
    return [(f.path, f.rule) for f in untested(root)]


def test_ready_srs_with_a_test_case_is_quiet(tmp_path: Path) -> None:
    write(tmp_path, SRS_PATH, READY_SRS)
    write(tmp_path, TC_PATH, TEST_CASE.format(steps="1. Fill.\n2. Send."))
    assert advice(tmp_path) == []


def test_ready_srs_without_a_test_case_is_advice_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write(tmp_path, SRS_PATH, READY_SRS)
    assert advice(tmp_path) == [(SRS_PATH, "no-test-case")]
    assert readiness(tmp_path) == []
    assert main(["readiness", str(tmp_path)]) == 0
    out, err = capsys.readouterr()
    assert out.splitlines() == [
        f"{SRS_PATH}: no-test-case: ready SRS that no TestCase tests (advice)"
    ]
    assert "0 gaps" in err
    assert "complete only on the combined trees" in err


def test_srs_at_intake_or_with_gaps_is_not_listed(tmp_path: Path) -> None:
    write(tmp_path, "spec/features/FEAT-IPC-PORTS/SRS-IPC-0414.md", SRS_AT_INTAKE)
    # Claims srs-ready@1 but lacks a section: a gap, so not ready, so no advice.
    write(tmp_path, SRS_PATH, READY_SRS.replace("## Failure cases\n", "## Notes\n"))
    assert readiness(tmp_path) != []
    assert advice(tmp_path) == []


def test_one_test_case_linked_to_two_srs_covers_both(tmp_path: Path) -> None:
    write(tmp_path, SRS_PATH, READY_SRS)
    write(tmp_path, SRS_2_PATH, READY_SRS_2)
    two = TEST_CASE.replace(
        'tests: ["[[SRS-IPC-0412]]"]', 'tests: ["[[SRS-IPC-0412]]", "[[SRS-IPC-0413]]"]'
    )
    write(tmp_path, TC_PATH, two.format(steps="1. Fill."))
    assert advice(tmp_path) == []
    write(tmp_path, TC_PATH, TEST_CASE.format(steps="1. Fill."))
    assert advice(tmp_path) == [(SRS_2_PATH, "no-test-case")]


def test_stub_test_case_counts(tmp_path: Path) -> None:
    write(tmp_path, SRS_PATH, with_tested_by(READY_SRS, "TC-IPC-0990"))
    write(tmp_path, "spec/stubs/0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b23.md", TC_STUB)
    assert advice(tmp_path) == []


def test_link_stored_only_as_tested_by_counts(tmp_path: Path) -> None:
    # The test case is not in this tree (withheld): the SRS's own link still counts.
    write(tmp_path, SRS_PATH, with_tested_by(READY_SRS, "TC-IPC-7777"))
    assert advice(tmp_path) == []
    # A tested_by naming an item of another type in the tree does not.
    write(tmp_path, SRS_PATH, with_tested_by(READY_SRS, "FEAT-IPC-PORTS"))
    write(tmp_path, "spec/features/FEAT-IPC-PORTS/feature.md", FEATURE)
    assert advice(tmp_path) == [(SRS_PATH, "no-test-case")]


def test_a_real_gap_still_exits_1_beside_advice(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    write(tmp_path, SRS_PATH, READY_SRS)
    write(tmp_path, SRS_2_PATH, READY_SRS_2.replace("## Failure cases\n", "## Notes\n"))
    assert main(["readiness", str(tmp_path)]) == 1
    out, err = capsys.readouterr()
    assert f"{SRS_PATH}: no-test-case" in out
    assert f"{SRS_2_PATH}: missing-section" in out
    assert "1 gap\n" in err


def test_stub_of_another_type_in_tested_by_does_not_count(tmp_path: Path) -> None:
    write(tmp_path, SRS_PATH, with_tested_by(READY_SRS, "TC-IPC-0990"))
    stub = TC_STUB.replace("type: TestCase", "type: Requirement")
    write(tmp_path, "spec/stubs/0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b23.md", stub)
    assert advice(tmp_path) == [(SRS_PATH, "no-test-case")]


def test_srs_without_a_template_key_uses_the_default(tmp_path: Path) -> None:
    write(tmp_path, SRS_PATH, READY_SRS.replace("template: srs-ready@1\n", ""))
    assert advice(tmp_path) == [(SRS_PATH, "no-test-case")]


def test_restricted_srs_tested_from_the_open_tree(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Boundary rule: the link lives on the open test case, the SRS is a mirror stub there.
    restricted, open_tree = tmp_path / "restricted", tmp_path / "open"
    write(restricted, SRS_PATH, READY_SRS.replace("tier: open", "tier: restricted"))
    mirror = (
        f"---\nuid: {UID_A}\nnumber: SRS-IPC-0412\ntype: Requirement\n"
        "stub: mirror\ntier: restricted\n---\n"
    )
    write(open_tree, f"spec/stubs/{UID_A}.md", mirror)
    write(open_tree, TC_PATH, TEST_CASE.format(steps="1. Fill."))
    assert advice(restricted) == [(SRS_PATH, "no-test-case")]
    assert untested(restricted, open_tree) == []
    assert untested(open_tree) == []  # a stub is never a ready SRS
    assert main(["readiness", str(restricted), "--open", str(open_tree)]) == 0
    out, err = capsys.readouterr()
    assert out == ""
    # Without the open tree the advice shows, with the note on how to complete it.
    assert main(["readiness", str(restricted)]) == 0
    out, err = capsys.readouterr()
    assert "no-test-case" in out
    assert "--open OPEN" in err
    with pytest.raises(SystemExit):
        main(["readiness", str(restricted), "--open", str(tmp_path / "missing")])
