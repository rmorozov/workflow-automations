"""backlog-sync likec4 on a synthetic LikeC4 dump and item tree (BS-004).

The dump below has the shape `likec4 export json --skip-layout` writes with likec4
1.61.1 (elements keyed by FQN, views keyed by id with `_type`, element `metadata`
values as strings or lists of strings), trimmed to the keys the checks read plus a few
they must ignore. The item files are literal Markdown with YAML front matter.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from workflow_automations.backlog_sync.check import check_open
from workflow_automations.backlog_sync.cli import main
from workflow_automations.backlog_sync.likec4 import (
    INDEX_MARKER,
    LikeC4Error,
    load_model,
    report,
    sync_indexes,
)

DUMP = """\
{
  "_stage": "computed",
  "projectId": "default",
  "project": {"id": "default"},
  "specification": {"elements": {"system": {}, "component": {}, "actor": {}}},
  "elements": {
    "kernel": {"style": {}, "title": "Kernel", "kind": "system", "id": "kernel"},
    "kernel.ipc": {
      "metadata": {"idl": "ipc-idl:ipc.idl"},
      "style": {}, "title": "IPC", "kind": "component", "id": "kernel.ipc"
    },
    "kernel.ipc.ports": {
      "metadata": {"idl": ["ipc-idl:ports.idl", "ipc-idl:ports_admin.idl"], "team": "ipc"},
      "style": {},
      "links": [{"url": "../idl/ports.idl", "title": "IDL"}],
      "title": "Ports", "kind": "component", "id": "kernel.ipc.ports"
    },
    "kernel.sched": {
      "metadata": {"idl": "sched-idl:sched.idl"},
      "style": {}, "title": "Scheduler", "kind": "component", "id": "kernel.sched"
    }
  },
  "relations": {},
  "globals": {},
  "views": {
    "index": {"_type": "element", "id": "index", "title": "Landscape view", "nodes": []},
    "send-message": {"_type": "dynamic", "id": "send-message", "title": "Send", "nodes": []}
  },
  "deployments": {"elements": {}, "relations": {}},
  "imports": {},
  "manualLayouts": {}
}
"""

DESC = "<!-- field: Description -->\nText.\n"

TREE = {
    "spec/features/FEAT-KERNEL/feature.md": """\
---
uid: 0193a5f2-7c1e-7001-9d40-000000000001
number: FEAT-KERNEL
type: Feature
tier: open
title: Kernel
likec4: [kernel]
---
<!-- field: Description -->
Text.
""",
    "spec/features/FEAT-IPC/feature.md": """\
---
uid: 0193a5f2-7c1e-7002-9d40-000000000002
number: FEAT-IPC
type: Feature
tier: open
title: Inter-process communication
likec4: [kernel.ipc]
---
<!-- field: Description -->
Text.
""",
    "spec/features/FEAT-PORTS/feature.md": """\
---
uid: 0193a5f2-7c1e-7003-9d40-000000000003
number: FEAT-PORTS
type: Feature
tier: open
title: Ports
likec4:
  - kernel.ipc.ports
---
<!-- field: Description -->
Text.
""",
    "spec/features/FEAT-SCHED/feature.md": """\
---
uid: 0193a5f2-7c1e-7004-9d40-000000000004
number: FEAT-SCHED
type: Feature
tier: open
title: Scheduler
likec4: [kernel.sched]
---
<!-- field: Description -->
Text.
""",
    "spec/features/FEAT-SCHED-POLICY/feature.md": """\
---
uid: 0193a5f2-7c1e-7005-9d40-000000000005
number: FEAT-SCHED-POLICY
type: Feature
tier: open
title: Scheduling policy
likec4: [kernel.sched]
---
<!-- field: Description -->
Text.
""",
    "spec/features/FEAT-TRACE/feature.md": """\
---
uid: 0193a5f2-7c1e-7006-9d40-000000000006
number: FEAT-TRACE
type: Feature
tier: open
title: Tracing
---
<!-- field: Description -->
Text.
""",
    "spec/scenarios/US-0042/story.md": """\
---
uid: 0193a5f2-7c1e-7007-9d40-000000000007
number: US-0042
type: UserStory
tier: open
title: Send a message
parent: "[[FEAT-IPC]]"
view: send-message
---
<!-- field: Description -->
Text.
""",
    "spec/features/FEAT-PORTS/SRS-IPC-0001.md": """\
---
uid: 0193a5f2-7c1e-7008-9d40-000000000008
number: SRS-IPC-0001
type: Requirement
tier: open
title: Send on a full port fails
parent: "[[FEAT-PORTS]]"
allocated_to: [kernel.ipc.ports]
idl: ["ipc-idl:ports.idl#Send"]
---
<!-- field: Description -->
Text.
""",
    "spec/features/FEAT-IPC/SRS-IPC-0002.md": """\
---
uid: 0193a5f2-7c1e-7009-9d40-000000000009
number: SRS-IPC-0002
type: Requirement
tier: open
title: Receive blocks until a message arrives
parent: "[[FEAT-IPC]]"
allocated_to: [kernel.ipc]
idl: ["ipc-idl:ports.idl#Receive"]
---
<!-- field: Description -->
Text.
""",
    "spec/scenarios/US-0042/SRS-IPC-0003.md": """\
---
uid: 0193a5f2-7c1e-700a-9d40-00000000000a
number: SRS-IPC-0003
type: Requirement
tier: open
title: Queue depth is bounded
parent: "[[US-0042]]"
allocated_to: [kernel.ipc.queue]
---
<!-- field: Description -->
Text.
""",
    "spec/features/FEAT-SCHED/SRS-SCHED-0001.md": """\
---
uid: 0193a5f2-7c1e-700b-9d40-00000000000b
number: SRS-SCHED-0001
type: Requirement
tier: open
title: A send wakes the receiver
parent: "[[FEAT-SCHED]]"
allocated_to: [kernel.sched]
idl: ["ipc-idl:ports.idl#Send"]
---
<!-- field: Description -->
Text.
""",
}

# The whole report for DUMP and TREE: one unmapped Feature, one element with two
# Features, one unknown FQN, one IDL reference outside the allocated element.
EXPECTED = [
    "spec/features/FEAT-TRACE/feature.md: feature-unmapped: maps to no LikeC4 element",
    "spec/scenarios/US-0042/SRS-IPC-0003.md: unknown-element: "
    "`allocated_to` names kernel.ipc.queue, not a LikeC4 element",
    "spec/features/FEAT-SCHED/SRS-SCHED-0001.md: idl-outside: "
    "`idl` ipc-idl:ports.idl#Send belongs to kernel.ipc.ports, "
    "outside `allocated_to` (kernel.sched) and its sub-elements",
    "likec4/kernel.sched: element-several: 2 Features map to it: FEAT-SCHED, FEAT-SCHED-POLICY",
]

PORTS_INDEX = f"""\
{INDEX_MARKER}
# kernel.ipc.ports

Ports

## Features

- [[FEAT-PORTS]] Ports
"""

SCHED_INDEX = f"""\
{INDEX_MARKER}
# kernel.sched

Scheduler

## Features

- [[FEAT-SCHED]] Scheduler
- [[FEAT-SCHED-POLICY]] Scheduling policy
"""


def write_tree(root: Path, files: dict[str, str]) -> Path:
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return root


@pytest.fixture
def tree(tmp_path: Path) -> Path:
    return write_tree(tmp_path / "open", TREE)


@pytest.fixture
def dump(tmp_path: Path) -> Path:
    path = tmp_path / "likec4.json"
    path.write_text(DUMP, encoding="utf-8")
    return path


def lines(tree: Path, dump: Path, **kwargs) -> list[str]:
    return [str(f) for f in report(tree, load_model(dump), **kwargs).findings]


def edited(rel: str, old: str, new: str) -> dict[str, str]:
    assert old in TREE[rel]
    return {rel: TREE[rel].replace(old, new)}


def test_acceptance_report_lists_exactly_four_findings(tree: Path, dump: Path, capsys) -> None:
    assert check_open(tree) == []  # the item tree itself is clean
    assert sorted(lines(tree, dump)) == sorted(EXPECTED)
    assert main(["likec4", "--model", str(dump), "--tree", str(tree)]) == 0
    out, err = capsys.readouterr()
    assert sorted(out.splitlines()) == sorted(EXPECTED)
    assert err.splitlines() == ["4 findings"]


def test_idl_on_sub_element_belongs_to_the_allocated_parent(tree: Path, dump: Path) -> None:
    # SRS-IPC-0002 is allocated to kernel.ipc; ports.idl is on kernel.ipc.ports.
    assert not any("SRS-IPC-0002" in line for line in lines(tree, dump))


def test_idl_on_parent_element_is_outside_a_child_allocation(tree: Path, dump: Path) -> None:
    write_tree(
        tree,
        edited(
            "spec/features/FEAT-PORTS/SRS-IPC-0001.md",
            "ipc-idl:ports.idl#Send",
            "ipc-idl:ipc.idl#Open",
        ),
    )
    assert (
        "spec/features/FEAT-PORTS/SRS-IPC-0001.md: idl-outside: `idl` ipc-idl:ipc.idl#Open "
        "belongs to kernel.ipc, outside `allocated_to` (kernel.ipc.ports) and its sub-elements"
    ) in lines(tree, dump)


def test_idl_syntax_unlinked_and_unallocated(tree: Path, dump: Path) -> None:
    rel = "spec/features/FEAT-PORTS/SRS-IPC-0001.md"
    write_tree(
        tree,
        {
            rel: TREE[rel]
            .replace('idl: ["ipc-idl:ports.idl#Send"]', 'idl: ["ports.idl#Send", "x:y.idl#Z"]')
            .replace("allocated_to: [kernel.ipc.ports]\n", "")
        },
    )
    got = [line for line in lines(tree, dump) if line.startswith(rel)]
    assert got == [
        f"{rel}: idl-syntax: `idl` entry 'ports.idl#Send' is not repo:path#Declaration",
        f"{rel}: idl-unlinked: `idl` x:y.idl#Z is linked to no LikeC4 element",
    ]
    write_tree(tree, {rel: TREE[rel].replace("allocated_to: [kernel.ipc.ports]\n", "")})
    assert (
        f"{rel}: idl-outside: `idl` ipc-idl:ports.idl#Send belongs to kernel.ipc.ports, "
        "outside `allocated_to` (no element) and its sub-elements"
    ) in lines(tree, dump)


def test_element_naming_one_declaration_covers_only_that_one(tmp_path: Path, tree: Path) -> None:
    data = json.loads(DUMP)
    data["elements"]["kernel.sched"]["metadata"]["idl"] = ["ipc-idl:ports.idl#Wake"]
    path = tmp_path / "decl.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    write_tree(
        tree,
        edited(
            "spec/features/FEAT-SCHED/SRS-SCHED-0001.md",
            "ipc-idl:ports.idl#Send",
            "ipc-idl:ports.idl#Wake",
        ),
    )
    assert not any("SRS-SCHED-0001" in line for line in lines(tree, path))
    write_tree(
        tree,
        {
            "spec/features/FEAT-SCHED/SRS-SCHED-0001.md": TREE[
                "spec/features/FEAT-SCHED/SRS-SCHED-0001.md"
            ]
        },
    )
    # #Send is on kernel.ipc.ports (whole file), not on kernel.sched's #Wake.
    assert any("SRS-SCHED-0001.md: idl-outside" in line for line in lines(tree, path))


def test_feature_with_several_and_unknown_elements(tree: Path, dump: Path) -> None:
    write_tree(
        tree,
        edited(
            "spec/features/FEAT-TRACE/feature.md",
            "title: Tracing\n",
            "title: Tracing\nlikec4: [kernel.ipc, kernel.trace, kernel.ipc.ports, kernel.ipc]\n",
        ),
    )
    got = lines(tree, dump)
    rel = "spec/features/FEAT-TRACE/feature.md"
    assert f"{rel}: unknown-element: `likec4` names kernel.trace, not a LikeC4 element" in got
    assert f"{rel}: feature-several: maps to 2 elements: kernel.ipc, kernel.ipc.ports" in got
    assert not any(line.startswith(f"{rel}: feature-unmapped") for line in got)
    assert "likec4/kernel.ipc: element-several: 2 Features map to it: FEAT-IPC, FEAT-TRACE" in got


def test_feature_naming_only_unknown_elements_is_also_unmapped(tree: Path, dump: Path) -> None:
    write_tree(
        tree,
        edited(
            "spec/features/FEAT-TRACE/feature.md", "title: Tracing\n", "title: T\nlikec4: [x]\n"
        ),
    )
    got = [line for line in lines(tree, dump) if "FEAT-TRACE" in line]
    assert got == [
        "spec/features/FEAT-TRACE/feature.md: unknown-element: "
        "`likec4` names x, not a LikeC4 element",
        "spec/features/FEAT-TRACE/feature.md: feature-unmapped: maps to no LikeC4 element",
    ]


def test_unmapped_element_and_kind_filter(tree: Path, dump: Path) -> None:
    (tree / "spec/features/FEAT-KERNEL/feature.md").unlink()
    assert "likec4/kernel: element-unmapped: no Feature maps to it" in lines(tree, dump)
    filtered = lines(tree, dump, element_kinds=["component"])
    assert not any(line.startswith("likec4/kernel:") for line in filtered)
    assert any(line.startswith("likec4/kernel.sched: element-several") for line in filtered)


@pytest.mark.parametrize(
    ("view", "detail"),
    [
        ("missing-view", "`view` names missing-view, not a LikeC4 view"),
        ("index", "`view` names index, a element view, not dynamic"),
    ],
)
def test_story_view_must_be_a_dynamic_view(tree: Path, dump: Path, view: str, detail: str) -> None:
    write_tree(
        tree, edited("spec/scenarios/US-0042/story.md", "view: send-message", f"view: {view}")
    )
    assert f"spec/scenarios/US-0042/story.md: unknown-view: {detail}" in lines(tree, dump)


def test_stubs_are_ignored(tree: Path, dump: Path) -> None:
    write_tree(
        tree,
        {
            "spec/stubs/0193a5f2-7c1e-700c-9d40-00000000000c.md": """\
---
uid: 0193a5f2-7c1e-700c-9d40-00000000000c
number: FEAT-HIDDEN
type: Feature
stub: mirror
tier: restricted
---
"""
        },
    )
    assert sorted(lines(tree, dump)) == sorted(EXPECTED)


def test_malformed_element_idl_entry_is_reported(tmp_path: Path, tree: Path) -> None:
    data = json.loads(DUMP)
    data["elements"]["kernel.sched"]["metadata"]["idl"] = ["no-repo-here", "sched-idl:sched.idl"]
    path = tmp_path / "bad-idl.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    assert (
        "likec4/kernel.sched: idl-syntax: metadata `idl` entry 'no-repo-here' is not "
        "repo:path[#Declaration]"
    ) in lines(tree, path)


def test_idl_key_option(tmp_path: Path, tree: Path, capsys) -> None:
    text = DUMP.replace('"idl":', '"interfaces":')
    path = tmp_path / "keyed.json"
    path.write_text(text, encoding="utf-8")
    assert (
        main(["likec4", "--model", str(path), "--tree", str(tree), "--idl-key", "interfaces"]) == 0
    )
    out, _ = capsys.readouterr()
    assert sorted(out.splitlines()) == sorted(EXPECTED)


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("{not json", "not JSON"),
        ('{"elements": {}}', "no `elements` and `views`"),
        ('"just a string"', "not a likec4 export json dump"),
        ('{"elements": {"bad name": {}}, "views": {}}', "is not a LikeC4 FQN"),
        ('{"elements": {"a": {"metadata": {"idl": 3}}}, "views": {}}', "not a string or list"),
        ('{"elements": {}, "views": {"v": {}}}', "has no `_type`"),
    ],
)
def test_unreadable_dump_exits_2(
    tmp_path: Path, tree: Path, text: str, message: str, capsys
) -> None:
    path = tmp_path / "bad.json"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(LikeC4Error, match=message):
        load_model(path)
    assert main(["likec4", "--model", str(path), "--tree", str(tree)]) == 2
    assert message in capsys.readouterr().err


def test_missing_dump_and_tree(tmp_path: Path, tree: Path, dump: Path, capsys) -> None:
    assert main(["likec4", "--model", str(tmp_path / "nope.json"), "--tree", str(tree)]) == 2
    with pytest.raises(SystemExit) as exc:
        main(["likec4", "--model", str(dump), "--tree", str(tmp_path / "nope")])
    assert exc.value.code == 2


def test_multi_project_dump_needs_project(tmp_path: Path, tree: Path, capsys) -> None:
    one = json.loads(DUMP)
    other = json.loads(DUMP)
    other["projectId"] = "product-a"
    other["elements"] = {}
    path = tmp_path / "multi.json"
    path.write_text(json.dumps([other, one]), encoding="utf-8")
    assert main(["likec4", "--model", str(path), "--tree", str(tree)]) == 2
    assert "2 projects (default, product-a); choose one with --project" in capsys.readouterr().err
    assert main(["likec4", "--model", str(path), "--tree", str(tree), "--project", "default"]) == 0
    assert sorted(capsys.readouterr().out.splitlines()) == sorted(EXPECTED)
    assert main(["likec4", "--model", str(path), "--tree", str(tree), "--project", "x"]) == 2


def test_tree_findings_are_noted(tree: Path, dump: Path, capsys) -> None:
    write_tree(tree, {"spec/features/FEAT-BROKEN/feature.md": "no front matter\n"})
    assert main(["likec4", "--model", str(dump), "--tree", str(tree)]) == 0
    err = capsys.readouterr().err
    assert "note: 1 file-level check finding(s) in the tree" in err


# Element indexes


def test_indexes_render_features_per_element(tree: Path, dump: Path) -> None:
    result = report(tree, load_model(dump))
    indexes = result.indexes
    assert sorted(indexes) == [
        "kernel.ipc.md",
        "kernel.ipc.ports.md",
        "kernel.md",
        "kernel.sched.md",
    ]
    assert indexes["kernel.ipc.ports.md"] == PORTS_INDEX
    assert indexes["kernel.sched.md"] == SCHED_INDEX


def test_write_then_check_indexes(tree: Path, dump: Path, capsys) -> None:
    args = ["likec4", "--model", str(dump), "--tree", str(tree)]
    assert main([*args, "--check-indexes"]) == 0
    out = capsys.readouterr().out
    assert "spec/elements/kernel.sched.md: index-missing: not generated" in out
    assert main([*args, "--write-indexes"]) == 0
    assert sorted(capsys.readouterr().out.splitlines()) == sorted(EXPECTED)
    assert (tree / "spec/elements/kernel.sched.md").read_text(encoding="utf-8") == SCHED_INDEX
    assert check_open(tree) == []  # generated indexes are not items
    assert main([*args, "--check-indexes"]) == 0
    assert sorted(capsys.readouterr().out.splitlines()) == sorted(EXPECTED)


def test_stale_extra_and_foreign_indexes(tree: Path, dump: Path) -> None:
    result = report(tree, load_model(dump))
    indexes = result.indexes
    assert sync_indexes(tree, result, write=True) == []
    base = tree / "spec/elements"
    (base / "kernel.md").write_text(INDEX_MARKER + "\nhand edit\n", encoding="utf-8")
    (base / "kernel.gone.md").write_text(INDEX_MARKER + "\nold\n", encoding="utf-8")
    (base / "notes.md").write_text("# my notes\n", encoding="utf-8")
    assert sorted(map(str, sync_indexes(tree, result, write=False))) == [
        "spec/elements/kernel.gone.md: index-extra: no Feature maps to this element any more",
        "spec/elements/kernel.md: index-stale: differs from the generated index",
        "spec/elements/notes.md: index-foreign: not generated by backlog-sync; left in place",
    ]
    found = sync_indexes(tree, result, write=True)
    assert [f.rule for f in found] == ["index-foreign"]
    assert not (base / "kernel.gone.md").exists()
    assert (base / "kernel.md").read_text(encoding="utf-8") == indexes["kernel.md"]
    assert (base / "notes.md").read_text(encoding="utf-8") == "# my notes\n"


def test_foreign_file_at_an_index_name_is_not_overwritten(tree: Path, dump: Path) -> None:
    base = tree / "spec/elements"
    base.mkdir(parents=True)
    (base / "kernel.md").write_text("# written by hand\n", encoding="utf-8")
    result = report(tree, load_model(dump))
    found = sync_indexes(tree, result, write=True)
    assert [str(f) for f in found] == [
        "spec/elements/kernel.md: index-foreign: not generated by backlog-sync; left in place; "
        "kernel.md is not written"
    ]
    assert (base / "kernel.md").read_text(encoding="utf-8") == "# written by hand\n"


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_symlinks_are_never_written_through(tmp_path: Path, tree: Path, dump: Path) -> None:
    outside = tmp_path / "outside.md"
    outside.write_text(INDEX_MARKER + "\nkeep\n", encoding="utf-8")
    base = tree / "spec/elements"
    base.mkdir(parents=True)
    (base / "kernel.md").symlink_to(outside)
    result = report(tree, load_model(dump))
    found = sync_indexes(tree, result, write=True)
    assert [f.rule for f in found] == ["index-foreign"]
    assert outside.read_text(encoding="utf-8") == INDEX_MARKER + "\nkeep\n"

    linked = tmp_path / "linked"
    write_tree(
        linked,
        {"spec/features/FEAT-KERNEL/feature.md": TREE["spec/features/FEAT-KERNEL/feature.md"]},
    )
    target = tmp_path / "elsewhere"
    target.mkdir()
    (linked / "spec/elements").symlink_to(target)
    with pytest.raises(LikeC4Error, match="symbolic link"):
        sync_indexes(linked, result, write=True)
    assert list(target.iterdir()) == []


def test_names_differing_only_in_case_are_not_written(tmp_path: Path, tree: Path) -> None:
    data = json.loads(DUMP)
    data["elements"]["kernel.IPC"] = {"title": "IPC again", "kind": "component"}
    path = tmp_path / "case.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    write_tree(
        tree,
        edited(
            "spec/features/FEAT-TRACE/feature.md",
            "title: Tracing\n",
            "title: T\nlikec4: [kernel.IPC]\n",
        ),
    )
    result = report(tree, load_model(path))
    found = sync_indexes(tree, result, write=True)
    assert sorted(f.rule for f in found) == ["index-collision", "index-collision"]
    written = sorted(p.name for p in (tree / "spec/elements").iterdir())
    assert "kernel.ipc.md" not in written and "kernel.IPC.md" not in written
    assert "kernel.sched.md" in written


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
def test_foreign_file_differing_in_case_blocks_the_index(tree: Path, dump: Path) -> None:
    # On macOS or Windows, Kernel.md and kernel.md are one file: writing kernel.md would
    # truncate the hand-written Kernel.md, and writing kernel.sched.md would follow the
    # KERNEL.SCHED.md link. Both are left alone and both indexes are skipped.
    base = tree / "spec/elements"
    base.mkdir(parents=True)
    (base / "Kernel.md").write_text("# written by hand\n", encoding="utf-8")
    outside = tree.parent / "outside.md"
    outside.write_text("keep\n", encoding="utf-8")
    (base / "KERNEL.SCHED.md").symlink_to(outside)
    result = report(tree, load_model(dump))
    found = sorted(map(str, sync_indexes(tree, result, write=True)))
    assert found == [
        "spec/elements/KERNEL.SCHED.md: index-foreign: not generated by backlog-sync; "
        "left in place; kernel.sched.md is not written",
        "spec/elements/Kernel.md: index-foreign: not generated by backlog-sync; "
        "left in place; kernel.md is not written",
    ]
    names = sorted(p.name for p in base.iterdir())
    assert names == ["KERNEL.SCHED.md", "Kernel.md", "kernel.ipc.md", "kernel.ipc.ports.md"]
    assert (base / "Kernel.md").read_text(encoding="utf-8") == "# written by hand\n"
    assert outside.read_text(encoding="utf-8") == "keep\n"


def test_generated_index_renamed_in_case_is_rewritten(tree: Path, dump: Path, capsys) -> None:
    base = tree / "spec/elements"
    base.mkdir(parents=True)
    (base / "Kernel.Sched.md").write_text(INDEX_MARKER + "\nold\n", encoding="utf-8")
    result = report(tree, load_model(dump))
    checked = [str(f) for f in sync_indexes(tree, result, write=False)]
    assert (
        "spec/elements/Kernel.Sched.md: index-stale: named in other case than kernel.sched.md"
        in checked
    )
    assert sync_indexes(tree, result, write=True) == []
    names = sorted(p.name for p in base.iterdir())
    assert names == ["kernel.ipc.md", "kernel.ipc.ports.md", "kernel.md", "kernel.sched.md"]
    assert (base / "kernel.sched.md").read_text(encoding="utf-8") == SCHED_INDEX
    assert sync_indexes(tree, result, write=False) == []


def test_windows_device_names_are_not_written(tmp_path: Path, tree: Path) -> None:
    data = json.loads(DUMP)
    data["elements"]["aux"] = {"title": "Auxiliary", "kind": "system"}
    path = tmp_path / "aux.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    write_tree(
        tree,
        edited(
            "spec/features/FEAT-TRACE/feature.md", "title: Tracing\n", "title: T\nlikec4: [aux]\n"
        ),
    )
    result = report(tree, load_model(path))
    assert [str(f) for f in sync_indexes(tree, result, write=True)] == [
        "spec/elements/aux.md: index-reserved: a device name on Windows; not written"
    ]
    assert not (tree / "spec/elements/aux.md").exists()


def test_no_temporary_files_are_left(tree: Path, dump: Path) -> None:
    result = report(tree, load_model(dump))
    sync_indexes(tree, result, write=True)
    assert all(p.suffix == ".md" for p in (tree / "spec/elements").iterdir())


def test_failed_index_write_still_prints_the_report(tmp_path: Path, tree: Path, capsys) -> None:
    data = json.loads(DUMP)
    long_fqn = "kernel." + "x" * 300
    data["elements"][long_fqn] = {"title": "Long", "kind": "component"}
    path = tmp_path / "long.json"
    path.write_text(json.dumps(data), encoding="utf-8")
    write_tree(
        tree,
        edited(
            "spec/features/FEAT-TRACE/feature.md",
            "title: Tracing\n",
            f"title: T\nlikec4: [{long_fqn}]\n",
        ),
    )
    args = ["likec4", "--model", str(path), "--tree", str(tree), "--write-indexes"]
    assert main(args) == 2
    out, err = capsys.readouterr()
    assert "likec4/kernel.sched: element-several" in out
    assert "backlog-sync likec4: indexes:" in err
    assert not any(p.name.endswith(".tmp") for p in (tree / "spec/elements").iterdir())


@pytest.mark.parametrize(
    ("rel", "old", "new", "expected"),
    [
        (
            "spec/features/FEAT-KERNEL/feature.md",
            "likec4: [kernel]",
            "likec4: kernel",
            [
                "unchecked: `likec4` is not a list of strings; not checked",
                "feature-unmapped: maps to no LikeC4 element",
            ],
        ),
        (
            "spec/features/FEAT-SCHED/SRS-SCHED-0001.md",
            "allocated_to: [kernel.sched]",
            "allocated_to: kernel.sched",
            ["unchecked: `allocated_to` is not a list of strings; not checked"],
        ),
        (
            "spec/features/FEAT-SCHED/SRS-SCHED-0001.md",
            'idl: ["ipc-idl:ports.idl#Send"]',
            "idl:",
            ["unchecked: `idl` is not a list of strings; not checked"],
        ),
        (
            "spec/scenarios/US-0042/story.md",
            "view: send-message",
            "view: [send-message]",
            ["unchecked: `view` is not a view id; not checked"],
        ),
    ],
)
def test_malformed_reference_keys_are_reported_not_dropped(
    tree: Path, dump: Path, rel: str, old: str, new: str, expected: list[str]
) -> None:
    write_tree(tree, edited(rel, old, new))
    got = [line[len(rel) + 2 :] for line in lines(tree, dump) if line.startswith(rel + ":")]
    assert got == expected


def test_deeply_nested_json_is_unreadable(tmp_path: Path, tree: Path, capsys) -> None:
    path = tmp_path / "deep.json"
    path.write_text("[" * 200000 + "]" * 200000, encoding="utf-8")
    assert main(["likec4", "--model", str(path), "--tree", str(tree)]) == 2


# Index writes need complete input of one tier (owner's review of PR #64)

FEAT_KERNEL = "spec/features/FEAT-KERNEL/feature.md"


def test_parse_failure_never_prunes_an_index(tree: Path, dump: Path, capsys) -> None:
    args = ["likec4", "--model", str(dump), "--tree", str(tree), "--write-indexes"]
    assert main(args) == 0
    base = tree / "spec/elements"
    before = {p.name: p.read_bytes() for p in base.iterdir()}
    (tree / FEAT_KERNEL).write_text("---\nuid: [unclosed\n---\n", encoding="utf-8")
    capsys.readouterr()
    assert main(args) == 2
    out, err = capsys.readouterr()
    assert "likec4/kernel: element-unmapped" in out  # the advisory report still prints
    assert "refusing to write indexes from incomplete or mixed input" in err
    assert "nothing written" in err
    assert {p.name: p.read_bytes() for p in base.iterdir()} == before


def test_duplicate_uid_never_prunes_an_index(tree: Path, dump: Path) -> None:
    args = ["likec4", "--model", str(dump), "--tree", str(tree), "--write-indexes"]
    assert main(args) == 0
    before = (tree / "spec/elements/kernel.md").read_bytes()
    # A second file with FEAT-KERNEL's uid: load_tree keeps one and drops the other.
    write_tree(
        tree,
        {
            "spec/features/FEAT-KERNEL-COPY/feature.md": TREE[FEAT_KERNEL].replace(
                "number: FEAT-KERNEL", "number: FEAT-KERNEL-COPY"
            )
        },
    )
    assert main(args) == 2
    assert (tree / "spec/elements/kernel.md").read_bytes() == before


def test_intentional_unmapping_still_prunes(tree: Path, dump: Path) -> None:
    args = ["likec4", "--model", str(dump), "--tree", str(tree), "--write-indexes"]
    assert main(args) == 0
    write_tree(tree, edited(FEAT_KERNEL, "likec4: [kernel]\n", ""))
    assert check_open(tree) == []
    assert main(args) == 0
    assert not (tree / "spec/elements/kernel.md").exists()
    assert (tree / "spec/elements/kernel.sched.md").read_text(encoding="utf-8") == SCHED_INDEX


def test_misplaced_restricted_feature_leaks_nothing(tree: Path, dump: Path, capsys) -> None:
    write_tree(
        tree,
        {
            FEAT_KERNEL: TREE[FEAT_KERNEL]
            .replace("tier: open", "tier: restricted")
            .replace("title: Kernel", "title: Secret kernel codename")
        },
    )
    result = report(tree, load_model(dump))
    got = [str(f) for f in result.findings]
    assert f"{FEAT_KERNEL}: tier: `tier: restricted` in a run for the open tree; left out" in got
    assert "likec4/kernel: element-unmapped: no Feature maps to it" in got
    assert "kernel.md" not in result.indexes
    assert not any("Secret" in text or "FEAT-KERNEL" in text for text in result.indexes.values())
    with pytest.raises(LikeC4Error, match="1 full item"):
        sync_indexes(tree, result, write=True)
    assert not (tree / "spec/elements").exists()
    args = ["likec4", "--model", str(dump), "--tree", str(tree), "--write-indexes"]
    assert main(args) == 2
    assert "Secret" not in capsys.readouterr().out
    assert not (tree / "spec/elements").exists()


def test_restricted_tree_workflow(tmp_path: Path, dump: Path, capsys) -> None:
    restricted = write_tree(
        tmp_path / "restricted",
        {
            rel: text.replace("tier: open", "tier: restricted")
            for rel, text in TREE.items()
            if rel in (FEAT_KERNEL, "spec/features/FEAT-SCHED/feature.md")
        },
    )
    args = ["likec4", "--model", str(dump), "--tree", str(restricted), "--write-indexes"]
    assert main(args) == 2  # the default tier is open
    assert not (restricted / "spec/elements").exists()
    assert main([*args, "--tier", "restricted"]) == 0
    assert sorted(p.name for p in (restricted / "spec/elements").iterdir()) == [
        "kernel.md",
        "kernel.sched.md",
    ]
    out = capsys.readouterr().out
    assert "likec4/kernel.ipc: element-unmapped" in out


def test_check_indexes_still_runs_on_incomplete_input(tree: Path, dump: Path, capsys) -> None:
    (tree / FEAT_KERNEL).write_text("no front matter\n", encoding="utf-8")
    args = ["likec4", "--model", str(dump), "--tree", str(tree), "--check-indexes"]
    assert main(args) == 0
    assert "index-missing" in capsys.readouterr().out


@pytest.mark.skipif(os.name == "nt", reason="symlinks need privileges on Windows")
@pytest.mark.parametrize(
    "linked",
    ["spec/features", "spec/features/FEAT-KERNEL", "spec", f"{FEAT_KERNEL}"],
)
def test_linked_input_never_prunes_an_index(
    tmp_path: Path, tree: Path, dump: Path, linked: str, capsys
) -> None:
    args = ["likec4", "--model", str(dump), "--tree", str(tree), "--write-indexes"]
    assert main(args) == 0
    base = tree / "spec/elements"
    before = {p.name: p.read_bytes() for p in base.iterdir()}
    elements_backup = tmp_path / "elements-backup"
    if linked == "spec":
        base.rename(elements_backup)  # keep the indexes out of the moved tree
    moved = tmp_path / "moved"
    (tree / linked).rename(moved)
    (tree / linked).symlink_to(moved, target_is_directory=moved.is_dir())
    if linked == "spec":
        # spec/ itself is a link: the run must refuse before touching anything.
        capsys.readouterr()
        assert main(args) == 2
        assert "spec: input-unread: a symbolic link" in capsys.readouterr().out
        return
    capsys.readouterr()
    assert main(args) == 2
    out, err = capsys.readouterr()
    assert f"{linked}: input-unread: a symbolic link; item discovery does not follow links" in out
    assert "1 input path(s) not read" in err
    assert {p.name: p.read_bytes() for p in base.iterdir()} == before


def test_unlistable_directory_never_prunes_an_index(tree: Path, dump: Path, monkeypatch) -> None:
    # os.walk reports a directory it cannot list through onerror and skips it; a
    # chmod-based repro would not work as root, so the walk is made to fail directly.
    args = ["likec4", "--model", str(dump), "--tree", str(tree), "--write-indexes"]
    assert main(args) == 0
    before = (tree / "spec/elements/kernel.md").read_bytes()
    locked = tree / "spec/features/FEAT-KERNEL"
    real_walk = os.walk

    def walk(top, onerror=None, **kwargs):
        for current, dirs, files in real_walk(top, onerror=onerror, **kwargs):
            if locked.name in dirs:
                dirs.remove(locked.name)
                onerror(PermissionError(13, "Permission denied", str(locked)))
            yield current, dirs, files

    monkeypatch.setattr("workflow_automations.backlog_sync.likec4.os.walk", walk)
    assert main(args) == 2
    assert (tree / "spec/elements/kernel.md").read_bytes() == before
    findings = [str(f) for f in report(tree, load_model(dump)).findings]
    assert (
        "spec/features/FEAT-KERNEL: input-unread: cannot be listed: Permission denied" in findings
    )


def test_unread_inputs_ignores_generated_indexes(tree: Path, dump: Path) -> None:
    base = tree / "spec/elements"
    base.mkdir(parents=True)
    if os.name != "nt":
        (base / "x.md").symlink_to(tree / FEAT_KERNEL)
    result = report(tree, load_model(dump))
    assert result.unread_inputs == 0


# Editors racing an index write (owner's re-review of 401d436)

NOTES = b"# kernel notes\n\nWritten by a person after the scan.\n"


def _compete_before(monkeypatch, func: str, target: Path, action) -> list[int]:
    """Run ``action(target)`` once, right before the first likec4 ``os.<func>`` call."""
    real = getattr(os, func)
    calls: list[int] = []

    def wrapper(*args, **kwargs):
        if not calls:
            action(target)
        calls.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(f"workflow_automations.backlog_sync.likec4.os.{func}", wrapper)
    return calls


def test_file_created_after_the_scan_is_not_replaced(tree: Path, dump: Path, monkeypatch) -> None:
    target = tree / "spec/elements/kernel.md"
    result = report(tree, load_model(dump))
    calls = _compete_before(monkeypatch, "link", target, lambda p: p.write_bytes(NOTES))
    target.parent.mkdir(parents=True)
    found = [str(f) for f in sync_indexes(tree, result, write=True)]
    assert calls
    assert found == [
        "spec/elements/kernel.md: index-collision: created by another editor meanwhile; "
        "left in place"
    ]
    assert target.read_bytes() == NOTES
    assert (tree / "spec/elements/kernel.sched.md").read_text(encoding="utf-8") == SCHED_INDEX
    assert not [p for p in target.parent.iterdir() if p.name.startswith(".")]


def test_exclusive_create_without_hard_links(tree: Path, dump: Path, monkeypatch) -> None:
    def no_links(*args, **kwargs):
        raise PermissionError(1, "Operation not permitted")

    monkeypatch.setattr("workflow_automations.backlog_sync.likec4.os.link", no_links)
    target = tree / "spec/elements/kernel.md"
    result = report(tree, load_model(dump))
    real_open = os.open
    raced: list[int] = []

    def racing_open(path, flags, *args):
        if Path(path) == target and not raced:
            raced.append(1)
            target.write_bytes(NOTES)
        return real_open(path, flags, *args)

    monkeypatch.setattr("workflow_automations.backlog_sync.likec4.os.open", racing_open)
    found = [f.rule for f in sync_indexes(tree, result, write=True)]
    assert found == ["index-collision"]
    assert target.read_bytes() == NOTES
    assert (tree / "spec/elements/kernel.sched.md").read_text(encoding="utf-8") == SCHED_INDEX


def test_index_edited_after_the_scan_is_not_updated(tree: Path, dump: Path, monkeypatch) -> None:
    assert sync_indexes(tree, report(tree, load_model(dump)), write=True) == []
    write_tree(tree, edited(FEAT_KERNEL, "title: Kernel", "title: Kernel core"))
    result = report(tree, load_model(dump))
    target = tree / "spec/elements/kernel.md"
    _compete_before(monkeypatch, "rename", target, lambda p: p.write_bytes(NOTES))
    found = [str(f) for f in sync_indexes(tree, result, write=True)]
    assert found == [
        "spec/elements/kernel.md: index-changed: changed since it was read; left in place"
    ]
    assert target.read_bytes() == NOTES
    assert not [p for p in target.parent.iterdir() if p.name.startswith(".")]


def test_index_edited_after_the_scan_is_not_pruned(tree: Path, dump: Path, monkeypatch) -> None:
    assert sync_indexes(tree, report(tree, load_model(dump)), write=True) == []
    write_tree(tree, edited(FEAT_KERNEL, "likec4: [kernel]\n", ""))
    result = report(tree, load_model(dump))
    target = tree / "spec/elements/kernel.md"
    _compete_before(monkeypatch, "rename", target, lambda p: p.write_bytes(NOTES))
    found = [f.rule for f in sync_indexes(tree, result, write=True)]
    assert found == ["index-changed"]
    assert target.read_bytes() == NOTES


def test_index_replaced_by_a_link_after_the_scan_is_kept(
    tmp_path: Path, tree: Path, dump: Path, monkeypatch
) -> None:
    if os.name == "nt":
        pytest.skip("symlinks need privileges on Windows")
    assert sync_indexes(tree, report(tree, load_model(dump)), write=True) == []
    write_tree(tree, edited(FEAT_KERNEL, "likec4: [kernel]\n", ""))
    result = report(tree, load_model(dump))
    target = tree / "spec/elements/kernel.md"
    outside = tmp_path / "outside.md"
    outside.write_bytes(NOTES)

    def swap(path: Path) -> None:
        path.unlink()
        path.symlink_to(outside)

    _compete_before(monkeypatch, "rename", target, swap)
    assert [f.rule for f in sync_indexes(tree, result, write=True)] == ["index-changed"]
    assert target.is_symlink() and outside.read_bytes() == NOTES


def test_index_removed_after_the_scan(tree: Path, dump: Path, monkeypatch) -> None:
    assert sync_indexes(tree, report(tree, load_model(dump)), write=True) == []
    write_tree(tree, edited(FEAT_KERNEL, "likec4: [kernel]\n", ""))
    result = report(tree, load_model(dump))
    target = tree / "spec/elements/kernel.md"
    _compete_before(monkeypatch, "rename", target, lambda p: p.unlink())
    assert [str(f) for f in sync_indexes(tree, result, write=True)] == [
        "spec/elements/kernel.md: index-changed: removed by another editor; left alone"
    ]
    assert not target.exists()


def test_changed_index_is_kept_when_its_name_is_taken_again(
    tree: Path, dump: Path, monkeypatch
) -> None:
    assert sync_indexes(tree, report(tree, load_model(dump)), write=True) == []
    write_tree(tree, edited(FEAT_KERNEL, "likec4: [kernel]\n", ""))
    result = report(tree, load_model(dump))
    target = tree / "spec/elements/kernel.md"
    real_rename = os.rename

    def rename(src, dst):
        if Path(src) == target:
            target.write_bytes(NOTES)  # an editor rewrites it before the claim...
            real_rename(src, dst)
            target.write_bytes(b"second editor\n")  # ...and another one recreates the name
            return
        real_rename(src, dst)

    monkeypatch.setattr("workflow_automations.backlog_sync.likec4.os.rename", rename)
    (found,) = sync_indexes(tree, result, write=True)
    assert found.rule == "index-changed"
    kept = [p for p in target.parent.iterdir() if p.name.endswith("-kernel.md.claimed")]
    assert len(kept) == 1 and kept[0].name in found.detail
    assert kept[0].read_bytes() == NOTES
    assert target.read_bytes() == b"second editor\n"
