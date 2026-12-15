"""backlog-sync compose: effective product spec from platform baseline and overrides (BS-007).

Every item is a literal Markdown file with YAML front matter, written as an author
would, so each parser case is visible as the text it parses. The scenario: a platform
tree at two baselines (``5.x`` pinned by the product, ``trunk`` later), a product
overlay for os-a and a closed-part overlay.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml

from workflow_automations.backlog_sync.cli import main
from workflow_automations.backlog_sync.compose import (
    ComposeError,
    compose,
    parse_applies_to,
    parse_version,
    render_tsv,
)


def write(root: Path, rel: str, text: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def lines(findings) -> list[str]:
    return [str(f) for f in findings]


PORTS = "spec/features/FEAT-IPC-PORTS"

PLATFORM_FEATURE = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b01
number: FEAT-IPC-PORTS
type: Feature
tier: open
title: IPC ports
---
"""

# Contract, overridden by os-a.
SRS_IPC_0412 = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b11
number: SRS-IPC-0412
type: Requirement
parent: "[[FEAT-IPC-PORTS]]"
applies_to: [os-a >= 5, os-b]
contract: true
idl: [ipc/ports.idl#Port.Send]
tier: open
title: Port capacity
---

<!-- field: Description -->
A port queue holds at most `PORT_MAX_MSGS` messages.

<!-- field: AcceptanceCriteria -->
- AC-1: A send to a full port fails with `E_PORT_FULL` without blocking the sender.
"""

# No applies_to: every product and version. Extended by os-a.
SRS_IPC_0413 = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b12
number: SRS-IPC-0413
type: Requirement
parent: [[FEAT-IPC-PORTS]]
tier: open
title: Send right
---

<!-- field: Description -->
Only a holder of a send right can send to a port.
"""

# Contract implemented by the closed part.
SRS_IPC_0500 = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b13
number: SRS-IPC-0500
type: Requirement
parent: "[[FEAT-IPC-PORTS]]"
contract: true
idl: [ipc/ports.idl#Port.Order]
depends_on: [[SRS-IPC-0413]]
tier: open
title: Message order
---

<!-- field: Description -->
Messages from one sender are received in send order.
"""

SRS_IPC_0600 = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b14
number: SRS-IPC-0600
type: Requirement
parent: "[[FEAT-IPC-PORTS]]"
applies_to: [os-b]
tier: open
title: Server-only port quota
---
"""

# Dropped in 5.3: a range written as an entry plus a continuation entry.
SRS_IPC_0700 = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b15
number: SRS-IPC-0700
type: Requirement
parent: "[[FEAT-IPC-PORTS]]"
applies_to: [os-a >= 5.0, < 5.3]
tier: open
title: Legacy port names
---
"""

# Not a contract.
SRS_IPC_0800 = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b16
number: SRS-IPC-0800
type: Requirement
parent: "[[FEAT-IPC-PORTS]]"
tier: open
title: Port names are case sensitive
---
"""

PRODUCT_FEATURE = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4c01
number: FEAT-OSA-PORTS
type: Feature
tier: restricted
title: os-a port customisation
---
"""

SRS_OSA_0412 = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4c11
number: SRS-OSA-0412
type: Requirement
parent: "[[FEAT-OSA-PORTS]]"
applies_to: [os-a >= 5]
overrides: ["[[SRS-IPC-0412]]"]
tier: restricted
title: Port capacity on os-a
---

<!-- field: Description -->
A port queue holds at most 4096 messages.
"""

SRS_OSA_0413 = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4c12
number: SRS-OSA-0413
type: Requirement
parent: "[[FEAT-OSA-PORTS]]"
applies_to: [os-a]
extends:
  - [[SRS-IPC-0413]]
tier: restricted
title: Send rights are audited on os-a
---
"""

SRS_OSA_0900 = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4c13
number: SRS-OSA-0900
type: Requirement
parent: "[[FEAT-OSA-PORTS]]"
applies_to: [os-a]
tier: restricted
title: os-a port telemetry
---
"""

CLOSED_FEATURE = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4d01
number: FEAT-CLS-IPC
type: Feature
tier: restricted
title: Closed IPC implementation
---
"""

SRS_CLS_0500 = """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4d11
number: SRS-CLS-0500
type: Requirement
parent: "[[FEAT-CLS-IPC]]"
applies_to: [os-a]
implements: [[SRS-IPC-0500]]
tier: restricted
title: Closed port engine keeps send order
---
"""


@pytest.fixture
def trees(tmp_path: Path) -> dict[str, Path]:
    base = tmp_path / "platform-5.x"
    for rel, text in [
        ("feature.md", PLATFORM_FEATURE),
        ("SRS-IPC-0412.md", SRS_IPC_0412),
        ("SRS-IPC-0413.md", SRS_IPC_0413),
        ("SRS-IPC-0500.md", SRS_IPC_0500),
        ("SRS-IPC-0600.md", SRS_IPC_0600),
        ("SRS-IPC-0700.md", SRS_IPC_0700),
        ("SRS-IPC-0800.md", SRS_IPC_0800),
    ]:
        write(base, f"{PORTS}/{rel}", text)

    # trunk: 0412 has a new criterion; 0413 moved to another Feature and file name;
    # 0500 only writes its depends_on link quoted. None but 0412 says something new.
    trunk = tmp_path / "platform-trunk"
    for rel, text in [
        ("feature.md", PLATFORM_FEATURE),
        (
            "SRS-IPC-0412.md",
            SRS_IPC_0412 + "- AC-2: A send to a port with free capacity enqueues one message.\n",
        ),
        (
            "SRS-IPC-0413-send-right.md",
            SRS_IPC_0413.replace("[[FEAT-IPC-PORTS]]", '"[[FEAT-IPC-QUEUES]]"'),
        ),
        (
            "SRS-IPC-0500.md",
            SRS_IPC_0500.replace(
                "depends_on: [[SRS-IPC-0413]]", 'depends_on: ["[[SRS-IPC-0413]]"]'
            ),
        ),
    ]:
        write(trunk, f"{PORTS}/{rel}", text)

    product = tmp_path / "os-a"
    for rel, text in [
        ("feature.md", PRODUCT_FEATURE),
        ("SRS-OSA-0412.md", SRS_OSA_0412),
        ("SRS-OSA-0413.md", SRS_OSA_0413),
        ("SRS-OSA-0900.md", SRS_OSA_0900),
    ]:
        write(product, f"spec/features/FEAT-OSA-PORTS/{rel}", text)

    closed = tmp_path / "closed"
    write(closed, "spec/features/FEAT-CLS-IPC/feature.md", CLOSED_FEATURE)
    write(closed, "spec/features/FEAT-CLS-IPC/SRS-CLS-0500.md", SRS_CLS_0500)
    return {"base": base, "trunk": trunk, "product": product, "closed": closed}


def numbers(result) -> list[str]:
    return [row.number for row in result.rows]


def test_effective_set_of_os_a_5_3(trees: dict[str, Path]) -> None:
    result = compose([trees["base"]], [trees["product"], trees["closed"]], "os-a", "5.3")
    assert lines(result.findings) == []
    # 0412 is replaced by the override; 0600 is os-b only; 0700 was dropped in 5.3.
    assert numbers(result) == [
        "SRS-CLS-0500",
        "SRS-IPC-0413",
        "SRS-IPC-0500",
        "SRS-IPC-0800",
        "SRS-OSA-0412",
        "SRS-OSA-0413",
        "SRS-OSA-0900",
    ]
    assert render_tsv(result.rows) == (
        "number\tuid\ttree\tpath\toverrides\textends\timplements\n"
        "SRS-CLS-0500\t0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4d11\toverlay-2\t"
        "spec/features/FEAT-CLS-IPC/SRS-CLS-0500.md\t\t\tSRS-IPC-0500\n"
        "SRS-IPC-0413\t0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b12\tplatform\t"
        f"{PORTS}/SRS-IPC-0413.md\t\t\t\n"
        "SRS-IPC-0500\t0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b13\tplatform\t"
        f"{PORTS}/SRS-IPC-0500.md\t\t\t\n"
        "SRS-IPC-0800\t0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b16\tplatform\t"
        f"{PORTS}/SRS-IPC-0800.md\t\t\t\n"
        "SRS-OSA-0412\t0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4c11\toverlay\t"
        "spec/features/FEAT-OSA-PORTS/SRS-OSA-0412.md\tSRS-IPC-0412\t\t\n"
        "SRS-OSA-0413\t0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4c12\toverlay\t"
        "spec/features/FEAT-OSA-PORTS/SRS-OSA-0413.md\t\tSRS-IPC-0413\t\n"
        "SRS-OSA-0900\t0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4c13\toverlay\t"
        "spec/features/FEAT-OSA-PORTS/SRS-OSA-0900.md\t\t\t\n"
    )


def test_version_range_keeps_dropped_srs_before_5_3(trees: dict[str, Path]) -> None:
    result = compose([trees["base"]], [trees["product"]], "os-a", "5.2.9")
    assert "SRS-IPC-0700" in numbers(result)
    # 5.3.0 is 5.3: trailing zeros do not matter.
    result = compose([trees["base"]], [trees["product"]], "os-a", "5.3.0")
    assert "SRS-IPC-0700" not in numbers(result)


def test_other_product_gets_the_platform_without_os_a_overlays(trees: dict[str, Path]) -> None:
    result = compose([trees["base"]], [trees["product"], trees["closed"]], "os-b", "1")
    # os-a overlay SRS do not apply, so nothing is overridden for os-b.
    assert lines(result.findings) == []
    assert numbers(result) == [
        "SRS-IPC-0412",
        "SRS-IPC-0413",
        "SRS-IPC-0500",
        "SRS-IPC-0600",
        "SRS-IPC-0800",
    ]


def test_version_below_every_range_drops_the_srs(trees: dict[str, Path]) -> None:
    # os-a 4: 0412 (os-a >= 5) and its override (os-a >= 5) are both out.
    result = compose([trees["base"]], [trees["product"]], "os-a", "4.9")
    assert lines(result.findings) == []
    assert "SRS-IPC-0412" not in numbers(result)
    assert "SRS-OSA-0412" not in numbers(result)


def test_overridden_srs_changed_upstream_is_reported(trees: dict[str, Path]) -> None:
    result = compose(
        [trees["base"]],
        [trees["product"], trees["closed"]],
        "os-a",
        "5.3",
        upstream=[trees["trunk"]],
    )
    assert lines(result.findings) == []
    # 0413 only moved; 0500 only changed link quoting: neither is a change.
    assert lines(result.upstream) == [
        "overlay/spec/features/FEAT-OSA-PORTS/SRS-OSA-0412.md: upstream-changed: "
        "overrides SRS-IPC-0412, changed upstream in "
        f"upstream/{PORTS}/SRS-IPC-0412.md: field AcceptanceCriteria"
    ]


def test_contract_change_under_implementation_and_removal_are_reported(
    trees: dict[str, Path],
) -> None:
    write(
        trees["trunk"],
        f"{PORTS}/SRS-IPC-0500.md",
        SRS_IPC_0500.replace("idl: [ipc/ports.idl#Port.Order]", "idl: [ipc/ports.idl#Port.Seq]"),
    )
    (trees["trunk"] / PORTS / "SRS-IPC-0413-send-right.md").unlink()
    result = compose(
        [trees["base"]],
        [trees["product"], trees["closed"]],
        "os-a",
        "5.3",
        upstream=[trees["trunk"]],
    )
    assert [(f.path.split("/")[-1], f.rule) for f in result.upstream] == [
        ("SRS-CLS-0500.md", "upstream-changed"),
        ("SRS-OSA-0412.md", "upstream-changed"),
        ("SRS-OSA-0413.md", "upstream-removed"),
    ]
    assert result.upstream[0].detail.endswith(": key idl")


def test_target_withheld_upstream_is_reported(trees: dict[str, Path]) -> None:
    (trees["trunk"] / PORTS / "SRS-IPC-0412.md").unlink()
    write(
        trees["trunk"],
        "spec/stubs/0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b11.md",
        """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b11
number: SRS-IPC-0412
type: Requirement
stub: mirror
tier: restricted
---
""",
    )
    result = compose([trees["base"]], [trees["product"]], "os-a", "5.3", [trees["trunk"]])
    assert lines(result.upstream)[0].endswith(
        "upstream-removed: overrides SRS-IPC-0412, known upstream only as a mirror stub"
    )


def test_implements_non_contract_is_an_error(trees: dict[str, Path]) -> None:
    write(
        trees["closed"],
        "spec/features/FEAT-CLS-IPC/SRS-CLS-0800.md",
        """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4d12
number: SRS-CLS-0800
type: Requirement
parent: "[[FEAT-CLS-IPC]]"
applies_to: [os-a]
implements: ["[[SRS-IPC-0800]]"]
tier: restricted
title: Closed names
---
""",
    )
    result = compose([trees["base"]], [trees["closed"]], "os-a", "5.3")
    assert lines(result.findings) == [
        "overlay/spec/features/FEAT-CLS-IPC/SRS-CLS-0800.md: implements-non-contract: "
        "implements SRS-IPC-0800, which is not a contract SRS (no `contract: true`)"
    ]


def test_implements_non_contract_is_an_error_even_when_not_applicable(
    trees: dict[str, Path],
) -> None:
    write(
        trees["closed"],
        "spec/features/FEAT-CLS-IPC/SRS-CLS-0800.md",
        SRS_CLS_0500.replace("4d11", "4d12")
        .replace("SRS-CLS-0500", "SRS-CLS-0800")
        .replace("SRS-IPC-0500", "SRS-IPC-0800")
        .replace("[os-a]", "[os-c]"),
    )
    result = compose([trees["base"]], [trees["closed"]], "os-a", "5.3")
    assert [f.rule for f in result.findings] == ["implements-non-contract"]


def test_platform_implementation_is_checked_too(tmp_path: Path) -> None:
    # A closed platform part passed as a second --platform tree.
    base = tmp_path / "base"
    write(base, f"{PORTS}/feature.md", PLATFORM_FEATURE)
    write(base, f"{PORTS}/SRS-IPC-0800.md", SRS_IPC_0800)
    restricted = tmp_path / "restricted"
    write(restricted, "spec/features/FEAT-CLS-IPC/feature.md", CLOSED_FEATURE)
    write(
        restricted,
        "spec/features/FEAT-CLS-IPC/SRS-CLS-0500.md",
        SRS_CLS_0500.replace("SRS-IPC-0500", "SRS-IPC-0800"),
    )
    result = compose([base, restricted], [], "os-a", "5.3")
    assert [(f.path, f.rule) for f in result.findings] == [
        ("platform-2/spec/features/FEAT-CLS-IPC/SRS-CLS-0500.md", "implements-non-contract")
    ]


OVERRIDE_TEMPLATE = """\
---
uid: {uid}
number: {number}
type: Requirement
parent: "[[FEAT-OSA-PORTS]]"
applies_to: [os-a]
{key}: ["[[{target}]]"]
tier: restricted
title: Second overlay SRS
---
"""


def add_overlay(trees, number: str, key: str, target: str, uid_tail: str = "c21") -> None:
    write(
        trees["product"],
        f"spec/features/FEAT-OSA-PORTS/{number}.md",
        OVERRIDE_TEMPLATE.format(
            uid=f"0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4{uid_tail}",
            number=number,
            key=key,
            target=target,
        ),
    )


def rules_of(result) -> list[tuple[str, str]]:
    return [(f.path.split("/")[-1], f.rule) for f in result.findings]


def test_two_overrides_of_one_srs_conflict(trees: dict[str, Path]) -> None:
    add_overlay(trees, "SRS-OSA-0414", "overrides", "SRS-IPC-0412")
    result = compose([trees["base"]], [trees["product"]], "os-a", "5.3")
    assert lines(result.findings) == [
        "overlay/spec/features/FEAT-OSA-PORTS/SRS-OSA-0414.md: override-conflict: "
        "SRS-IPC-0412 is also overridden by SRS-OSA-0412 for os-a 5.3"
    ]


def test_override_of_srs_that_does_not_apply(trees: dict[str, Path]) -> None:
    add_overlay(trees, "SRS-OSA-0600", "overrides", "SRS-IPC-0600")
    result = compose([trees["base"]], [trees["product"]], "os-a", "5.3")
    assert lines(result.findings) == [
        "overlay/spec/features/FEAT-OSA-PORTS/SRS-OSA-0600.md: override-inapplicable: "
        "overrides SRS-IPC-0600, which does not apply to os-a 5.3"
    ]


def test_extending_an_overridden_srs(trees: dict[str, Path]) -> None:
    add_overlay(trees, "SRS-OSA-0415", "extends", "SRS-IPC-0412")
    result = compose([trees["base"]], [trees["product"]], "os-a", "5.3")
    assert lines(result.findings) == [
        "overlay/spec/features/FEAT-OSA-PORTS/SRS-OSA-0415.md: extends-overridden: "
        "extends SRS-IPC-0412, which SRS-OSA-0412 overrides for os-a 5.3"
    ]


@pytest.mark.parametrize(
    ("key", "target", "detail"),
    [
        ("overrides", "SRS-IPC-9999", "overrides SRS-IPC-9999, which is in no platform tree"),
        (
            "extends",
            "SRS-OSA-0900",
            "extends SRS-OSA-0900, which is in overlay, not in a platform tree",
        ),
        ("overrides", "FEAT-IPC-PORTS", "overrides FEAT-IPC-PORTS, a Feature, not a Requirement"),
    ],
)
def test_unusable_targets(trees, key: str, target: str, detail: str) -> None:
    add_overlay(trees, "SRS-OSA-0999", key, target)
    result = compose([trees["base"]], [trees["product"]], "os-a", "5.3")
    rule = {"overrides": "override-target", "extends": "extends-target"}[key]
    assert lines(result.findings) == [
        f"overlay/spec/features/FEAT-OSA-PORTS/SRS-OSA-0999.md: {rule}: {detail}"
    ]
    # An overlay SRS whose reference fails still ships: it was written for this product.
    assert "SRS-OSA-0999" in numbers(result)


def test_stub_target_needs_the_tree_with_the_file(trees: dict[str, Path]) -> None:
    write(
        trees["base"],
        "spec/stubs/0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b21.md",
        """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b21
number: SRS-IPC-0900
type: Requirement
stub: mirror
tier: restricted
---
""",
    )
    add_overlay(trees, "SRS-OSA-0901", "overrides", "SRS-IPC-0900")
    result = compose([trees["base"]], [trees["product"]], "os-a", "5.3")
    assert rules_of(result) == [("SRS-OSA-0901.md", "override-target")]
    assert "mirror stub; pass the tree that holds its file with --platform" in (
        result.findings[0].detail
    )
    assert result.withheld == ["SRS-IPC-0900"]

    # Given the restricted platform tree, the stub resolves to the full file.
    restricted = trees["base"].parent / "platform-restricted"
    write(
        restricted,
        f"{PORTS}/SRS-IPC-0900.md",
        """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b21
number: SRS-IPC-0900
type: Requirement
parent: "[[FEAT-IPC-PORTS]]"
tier: restricted
title: Restricted quota
---
""",
    )
    result = compose([trees["base"], restricted], [trees["product"]], "os-a", "5.3")
    assert lines(result.findings) == []
    assert result.withheld == []
    assert "SRS-IPC-0900" not in numbers(result)
    assert "SRS-OSA-0901" in numbers(result)


def test_override_on_a_platform_srs_is_an_error(trees: dict[str, Path]) -> None:
    write(
        trees["base"],
        f"{PORTS}/SRS-IPC-0800.md",
        SRS_IPC_0800.replace("tier: open", 'overrides: ["[[SRS-IPC-0413]]"]\ntier: open'),
    )
    result = compose([trees["base"]], [], "os-a", "5.3")
    assert lines(result.findings) == [
        f"platform/{PORTS}/SRS-IPC-0800.md: composition: `overrides` belongs on a product "
        "SRS in an overlay, not on a platform SRS"
    ]
    assert "SRS-IPC-0413" in numbers(result)


def test_same_uid_in_platform_and_overlay(trees: dict[str, Path]) -> None:
    write(
        trees["product"],
        "spec/features/FEAT-OSA-PORTS/SRS-OSA-0413.md",
        SRS_OSA_0413.replace("4c12", "4b12"),
    )
    result = compose([trees["base"]], [trees["product"]], "os-a", "5.3")
    assert rules_of(result) == [("SRS-OSA-0413.md", "unique-uid")]


def test_same_number_in_platform_and_overlay(trees: dict[str, Path]) -> None:
    write(
        trees["product"],
        "spec/features/FEAT-OSA-PORTS/SRS-OSA-0900.md",
        SRS_OSA_0900.replace("SRS-OSA-0900", "SRS-IPC-0800"),
    )
    result = compose([trees["base"]], [trees["product"]], "os-a", "5.3")
    assert rules_of(result) == [("SRS-OSA-0900.md", "unique-number")]


def test_unparsed_overlay_file_is_reported(trees: dict[str, Path]) -> None:
    write(trees["product"], "spec/features/FEAT-OSA-PORTS/SRS-OSA-0901.md", "no front matter\n")
    result = compose([trees["base"]], [trees["product"]], "os-a", "5.3")
    assert rules_of(result) == [("SRS-OSA-0901.md", "front-matter")]


def test_bad_applies_to_is_reported_and_srs_left_out(trees: dict[str, Path]) -> None:
    write(
        trees["product"],
        "spec/features/FEAT-OSA-PORTS/SRS-OSA-0900.md",
        SRS_OSA_0900.replace("applies_to: [os-a]", "applies_to: [os-a < 5, os-a >= 6]"),
    )
    result = compose([trees["base"]], [trees["product"]], "os-a", "7")
    assert rules_of(result) == [("SRS-OSA-0900.md", "applies-to")]
    assert "SRS-OSA-0900" not in numbers(result)


def front(text: str):
    """applies_to as YAML reads the literal front matter line."""
    return yaml.safe_load(text)["applies_to"]


@pytest.mark.parametrize(
    ("line", "product", "version", "expected"),
    [
        ("applies_to: [os-a >= 5.3, os-b]", "os-a", "5.3", True),
        ("applies_to: [os-a >= 5.3, os-b]", "os-a", "5.2", False),
        ("applies_to: [os-a >= 5.3, os-b]", "os-b", "1.0", True),
        ("applies_to: [os-a >= 5.3, os-b]", "os-c", "9", False),
        ("applies_to: [os-a >= 5.0, < 6]", "os-a", "5.9.9", True),
        ("applies_to: [os-a >= 5.0, < 6]", "os-a", "6", False),
        ("applies_to: [os-a >= 5 < 6]", "os-a", "6.0.1", False),
        ("applies_to: [os-a>=5]", "os-a", "5", True),
        ("applies_to: [os-a == 5.3]", "os-a", "5.3.0", True),
        ('applies_to: [os-a, "!= 5.4"]', "os-a", "5.4", False),
        ('applies_to: [os-a, "> 5"]', "os-a", "5.0.1", True),
        ("applies_to:\n  - os-a <= 5.3\n  - os-b\n", "os-a", "5.10", False),
    ],
)
def test_applies_to_expressions(line: str, product: str, version: str, expected: bool) -> None:
    parsed, error = parse_applies_to(front(line))
    assert error is None
    assert parsed.admits(product, parse_version(version)) is expected


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("applies_to: []", "`applies_to` is empty; omit the key to apply to every product"),
        (
            "applies_to: [os-a < 5, os-a >= 6]",
            "`applies_to` names os-a twice; write one range per product, "
            "e.g. `os-a >= 5, < 6` (unions are not supported)",
        ),
        ("applies_to: [< 6]", "`applies_to` entry '< 6' has no product to constrain"),
        ("applies_to: [os-a >= 5.x]", "`applies_to` entry 'os-a >= 5.x': '5.x' is not a version"),
        ("applies_to: [os-a 5.3]", "`applies_to` entry 'os-a 5.3': cannot read '5.3'"),
        ("applies_to: os-a", "`applies_to` must be a list of strings"),
        ("applies_to: [os/a]", "`applies_to` entry 'os/a': 'os/a' is not a product name"),
    ],
)
def test_applies_to_errors(line: str, message: str) -> None:
    assert parse_applies_to(front(line)) == (None, message)


def test_unquoted_continuation_starting_with_greater_than_is_not_yaml() -> None:
    # `>` opens a folded scalar in YAML, so a continuation entry that starts with it
    # must be quoted: `[os-a, "> 5"]`. `<` and `==` need no quotes.
    with pytest.raises(yaml.YAMLError):
        front("applies_to: [os-a, > 5]")


def test_bad_product_or_version_is_a_compose_error(trees: dict[str, Path]) -> None:
    with pytest.raises(ComposeError):
        compose([trees["base"]], [], "os a", "5")
    with pytest.raises(ComposeError):
        compose([trees["base"]], [], "os-a", "5.3-rc1")


def test_cli_writes_the_effective_set_and_refuses_to_overwrite(
    trees: dict[str, Path], tmp_path: Path, capsys
) -> None:
    out = tmp_path / "effective.tsv"
    argv = [
        "compose",
        "--platform",
        str(trees["base"]),
        "--overlay",
        str(trees["product"]),
        "--overlay",
        str(trees["closed"]),
        "--product",
        "os-a",
        "--version",
        "5.3",
        "--out",
        str(out),
    ]
    assert main(argv) == 0
    assert out.read_text(encoding="utf-8").splitlines()[1].startswith("SRS-CLS-0500\t")
    assert "7 effective requirement(s) for os-a 5.3" in capsys.readouterr().err

    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2
    assert "pass --force to overwrite it" in capsys.readouterr().err
    assert main(argv + ["--force"]) == 0


def test_cli_exits_1_with_upstream_changes(trees: dict[str, Path], capsys) -> None:
    argv = [
        "compose",
        "--platform",
        str(trees["base"]),
        "--overlay",
        str(trees["product"]),
        "--product",
        "os-a",
        "--version",
        "5.3",
        "--upstream",
        str(trees["trunk"]),
    ]
    assert main(argv) == 1
    captured = capsys.readouterr()
    assert captured.out.count("upstream-changed") == 1
    assert "0 finding(s), 1 upstream change(s)" in captured.err


def test_cli_rejects_bad_version(trees: dict[str, Path], capsys) -> None:
    with pytest.raises(SystemExit) as exc:
        main(["compose", "--platform", str(trees["base"]), "--product", "os-a", "--version", "x"])
    assert exc.value.code == 2
    assert "version must be dotted numbers" in capsys.readouterr().err


def compose_argv(trees: dict[str, Path], *extra: str) -> list[str]:
    return [
        "compose",
        "--platform",
        str(trees["base"]),
        "--overlay",
        str(trees["product"]),
        "--upstream",
        str(trees["trunk"]),
        "--product",
        "os-a",
        "--version",
        "5.3",
        *extra,
    ]


def snapshot(*roots: Path) -> dict[Path, bytes]:
    return {p: p.read_bytes() for root in roots for p in sorted(root.rglob("*")) if p.is_file()}


@pytest.mark.parametrize(
    "where",
    [
        "existing source file",
        "new file in a tree",
        "the tree root itself",
        "dot-dot path into a tree",
        "symlinked directory into a tree",
        "symlink to a source file",
        "overlay tree",
        "upstream tree",
    ],
)
def test_out_inside_an_input_tree_is_refused_even_with_force(
    trees: dict[str, Path], tmp_path: Path, capsys, where: str
) -> None:
    feature = trees["base"] / PORTS / "feature.md"
    if where == "existing source file":
        out = feature
    elif where == "new file in a tree":
        out = trees["base"] / PORTS / "effective.tsv"
    elif where == "the tree root itself":
        out = trees["base"]
    elif where == "dot-dot path into a tree":
        out = tmp_path / "elsewhere" / ".." / "platform-5.x" / PORTS / "feature.md"
        (tmp_path / "elsewhere").mkdir()
    elif where == "symlinked directory into a tree":
        (tmp_path / "link").symlink_to(trees["base"] / PORTS)
        out = tmp_path / "link" / "feature.md"
    elif where == "symlink to a source file":
        out = tmp_path / "out.tsv"
        out.symlink_to(feature)
    elif where == "overlay tree":
        out = trees["product"] / "spec/features/FEAT-OSA-PORTS/SRS-OSA-0412.md"
    else:
        out = trees["trunk"] / "effective.tsv"
    before = snapshot(trees["base"], trees["product"], trees["trunk"])
    with pytest.raises(SystemExit) as exc:
        main(compose_argv(trees, "--out", str(out), "--force"))
    assert exc.value.code == 2
    assert "input tree" in capsys.readouterr().err
    assert snapshot(trees["base"], trees["product"], trees["trunk"]) == before
    assert not (trees["base"] / PORTS / "effective.tsv").exists()
    assert not (trees["trunk"] / "effective.tsv").exists()


def test_out_hard_linked_to_a_source_file_is_refused(
    trees: dict[str, Path], tmp_path: Path, capsys
) -> None:
    feature = trees["base"] / PORTS / "feature.md"
    out = tmp_path / "out.tsv"
    out.hardlink_to(feature)
    with pytest.raises(SystemExit) as exc:
        main(compose_argv(trees, "--out", str(out), "--force"))
    assert exc.value.code == 2
    assert "hard link" in capsys.readouterr().err
    assert feature.read_text(encoding="utf-8") == PLATFORM_FEATURE


def test_out_beside_the_trees_is_written(trees: dict[str, Path], tmp_path: Path) -> None:
    out = tmp_path / "effective.tsv"
    assert main(compose_argv(trees, "--out", str(out))) == 1  # 0412 changed upstream
    assert out.read_text(encoding="utf-8").startswith("number\tuid\t")


def test_composition_link_without_brackets_is_reported(trees: dict[str, Path], capsys) -> None:
    write(
        trees["product"],
        "spec/features/FEAT-OSA-PORTS/SRS-OSA-0412.md",
        """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4c11
number: SRS-OSA-0412
type: Requirement
parent: "[[FEAT-OSA-PORTS]]"
applies_to: [os-a >= 5]
overrides: ["SRS-IPC-0412"]
tier: restricted
title: Port capacity on os-a
---
""",
    )
    argv = [
        "compose",
        "--platform",
        str(trees["base"]),
        "--overlay",
        str(trees["product"]),
        "--product",
        "os-a",
        "--version",
        "5.3",
    ]
    assert main(argv) == 1
    assert capsys.readouterr().out.splitlines() == [
        "overlay/spec/features/FEAT-OSA-PORTS/SRS-OSA-0412.md: link-syntax: `overrides` "
        "has a value that is not a [[number]] link: 'SRS-IPC-0412'"
    ]


def test_composition_key_on_a_feature_is_reported(trees: dict[str, Path]) -> None:
    write(
        trees["product"],
        "spec/features/FEAT-OSA-PORTS/feature.md",
        """\
---
uid: 0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4c01
number: FEAT-OSA-PORTS
type: Feature
overrides: ["[[FEAT-IPC-PORTS]]"]
tier: restricted
title: os-a port customisation
---
""",
    )
    result = compose([trees["base"]], [trees["product"]], "os-a", "5.3")
    assert lines(result.findings) == [
        "overlay/spec/features/FEAT-OSA-PORTS/feature.md: schema: key `overrides` is not "
        "allowed on a Feature"
    ]


def test_unrelated_schema_findings_stay_with_check(trees: dict[str, Path]) -> None:
    write(
        trees["product"],
        "spec/features/FEAT-OSA-PORTS/SRS-OSA-0900.md",
        SRS_OSA_0900.replace("tier: restricted", "tier: restricted\nowner: someone"),
    )
    result = compose([trees["base"]], [trees["product"]], "os-a", "5.3")
    assert lines(result.findings) == []
