"""ado_common.trailers: the commit trailer grammar shared by backlog-sync and cycle-time."""

from __future__ import annotations

import ast
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from workflow_automations.ado_common import trailers as trailers_module
from workflow_automations.ado_common.trailers import (
    COMPAT,
    SPEC_CHANGE,
    SPEC_ITEM,
    TFS,
    message_lines,
    parse_trailers,
    valid_uid,
)

UID_A = "0190b2c4-5e6f-7a1b-8c2d-3e4f5a6b7c8d"  # synthetic UUIDv7s
UID_B = "0190b2c4-5e70-7d2e-9f30-415263748596"
CHANGE_ID = "Change-Id: I8f3c2a9d0b6e4f1a7c5d3e2b1a0f9e8d7c6b5a43"

NEW_SRS = (
    "Add the boot log rotation requirement\n"
    "\n"
    "Two new SRS under the planning Feature.\n"
    "\n"
    "TFS: #48213\n"
    f"Spec-Item: {UID_A}\n"
    f"Spec-Item: {UID_B}\n"
    f"{CHANGE_ID}\n"
)


def test_two_spec_items_beside_tfs_are_both_returned():
    result = parse_trailers(NEW_SRS)
    assert result.tfs == [48213]
    assert result.spec_items == [UID_A, UID_B]
    assert result.problems == []


def test_all_footers_in_message_order():
    text = (
        "Fix\n\n"
        "TFS: #48213, #48390\n"
        "Spec-Change: I0a1b2c\n"
        "Compat: additive\n"
        f"Spec-Item: {UID_B}\n"
        "TFS: #48100\n"
        f"Spec-Item: {UID_A}\n"
        f"Spec-Item: {UID_B}\n"
    )
    result = parse_trailers(text)
    assert result.tfs == [48213, 48390, 48100]
    assert result.spec_changes == ["I0a1b2c"]
    assert result.compat == ["additive"]
    assert result.spec_items == [UID_B, UID_A, UID_B]  # duplicates kept for the caller
    assert result.problems == []


@pytest.mark.parametrize(
    "line",
    [
        "Spec-Item: 0190B2C4-5E6F-7A1B-8C2D-3E4F5A6B7C8D",  # not canonical lowercase
        "Spec-Item: 6f1c2a9d-0b6e-4f1a-8c5d-3e2b1a0f9e8d",  # UUIDv4
        f"Spec-Item: {UID_A}, {UID_B}",  # one uid per trailer
        f"Spec-Item: NEW-{UID_A}",  # the provisional number, not the uid
        f"Spec-Item:{UID_A}",
        f"Spec-Item : {UID_A}",
        f"Spec-Items: {UID_A}",
        "Spec-Item: ",
    ],
)
def test_malformed_spec_item(line):
    result = parse_trailers(f"Fix\n\nTFS: #48213\n{line}\n{CHANGE_ID}\n")
    assert result.spec_items == []
    assert [p.footer for p in result.problems] == [SPEC_ITEM]
    assert result.problems[0].message.startswith("line 4: ")
    assert result.tfs == [48213]


def test_spec_item_outside_the_block_is_a_problem():
    text = f"Fix\n\nSpec-Item: {UID_A}\nsee the SRS\n\nTFS: #48213\n"
    result = parse_trailers(text)
    assert result.spec_items == []
    assert [(p.footer, p.line) for p in result.problems] == [(SPEC_ITEM, 3)]
    assert "not in the last paragraph" in result.problems[0].detail


def test_continued_spec_item_is_taken_back():
    result = parse_trailers(f"Fix\n\nTFS: #48213\nSpec-Item: {UID_A}\n  {UID_B}\n")
    assert result.spec_items == []
    assert [(p.footer, p.line) for p in result.problems] == [(SPEC_ITEM, 5)]


def test_continued_spec_item_still_reports_an_indented_footer():
    text = f"Fix\n\nSpec-Item: {UID_A}\n  TFS: #48213\n"
    result = parse_trailers(text)
    assert result.tfs == []
    assert [(p.footer, p.line) for p in result.problems] == [(SPEC_ITEM, 4), (TFS, 4)]
    assert "indented" in result.problems[1].detail


def test_spec_item_indented_under_tfs_is_filed_under_both():
    result = parse_trailers(f"Fix\n\nTFS: #48213\n Spec-Item: {UID_A}\n")
    assert result.spec_items == []
    assert [(p.footer, p.line) for p in result.problems] == [(TFS, 4), (SPEC_ITEM, 4)]


def test_problems_name_their_footer():
    text = (
        "Fix\n\nTFS #48213 in the body\n\n"
        "TFS: 48213\nCompat: maybe\nSpec-Change: two refs\n"
        f"Spec-Item: {UID_A.upper()}\n"
    )
    result = parse_trailers(text)
    assert [(p.footer, p.line) for p in result.problems] == [
        (TFS, 3),
        (TFS, 5),
        (COMPAT, 6),
        (SPEC_CHANGE, 7),
        (SPEC_ITEM, 8),
    ]


def test_prose_starting_with_spec_item_is_not_a_footer():
    text = "Fix\n\nSpec items are listed below.\n\nTFS: #48213\n"
    assert parse_trailers(text).problems == []


def test_message_lines_drop_comments_and_scissors():
    scissors = "# ------------------------ >8 ------------------------"
    text = f"Fix\r\n# comment\r\n\r\nTFS: #1  \n{scissors}\nTFS: #2\n"
    assert message_lines(text) == ["Fix", "", "TFS: #1"]


def test_valid_uid():
    assert valid_uid(UID_A)
    assert not valid_uid(UID_A.upper())
    assert not valid_uid("not-a-uid")


def test_module_imports_no_tool_package():
    """Shared code: nothing from backlog_sync or cycle_time, statically or at import."""
    source = Path(trailers_module.__file__).read_text(encoding="utf-8")
    imported: list[str] = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            imported.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imported.append(node.module or "")
    assert all(name.split(".")[0] != "workflow_automations" for name in imported), imported
    code = (
        "import sys, workflow_automations.ado_common.trailers\n"
        "bad = [m for m in sys.modules if m.startswith(('workflow_automations.backlog_sync', "
        "'workflow_automations.cycle_time'))]\n"
        "assert not bad, bad\n"
    )
    subprocess.run([sys.executable, "-c", code], check=True)


def _git_values(text: str, key: str, cwd: Path) -> list[str]:
    git = shutil.which("git")
    if git is None:
        pytest.skip("git is not installed")
    out = subprocess.run(
        [git, "-c", "core.commentChar=#", "interpret-trailers", "--parse"],
        input=text,
        capture_output=True,
        text=True,
        check=True,
        cwd=cwd,
    ).stdout
    values = []
    for line in out.splitlines():
        name, _, value = line.partition(":")
        if name.lower() == key.lower():
            values.append(value.strip())
    return values


@pytest.mark.parametrize(
    "text",
    [
        NEW_SRS,
        f"Fix\n\nSpec-Item: {UID_A}\nsee the SRS\n\nTFS: #48213\n",
        f"Fix\n\nTFS: #48213\nSpec-Item: {UID_A}\n---\nSpec-Item: {UID_B}\n",
        f"Fix\n\nTFS: #48213\nSpec-Item: {UID_A}\n  continued\n",
        f"Fix\n\nTFS: #48213\nspec-item: {UID_A}\n",
        f"Spec-Item: {UID_A}\n",
    ],
)
def test_accepted_spec_items_match_git(text, tmp_path):
    """Each uid we return, git parses as a Spec-Item trailer; any it parses that we do
    not return comes with a problem."""
    git_values = _git_values(text, SPEC_ITEM, tmp_path)
    result = parse_trailers(text)
    assert set(result.spec_items) <= set(git_values)
    if set(git_values) - set(result.spec_items):
        assert any(p.footer == SPEC_ITEM for p in result.problems)
    assert re.fullmatch(r"[0-9a-f-]*", "".join(result.spec_items))
