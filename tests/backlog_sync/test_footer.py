"""backlog-sync footer: commit trailers on literal synthetic messages and a snapshot."""

from __future__ import annotations

import io
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

from workflow_automations.backlog_sync.cli import main
from workflow_automations.backlog_sync.footer import (
    ADVICE,
    ERROR,
    CollectionError,
    Options,
    Snapshots,
    check_message,
    has_errors,
    parse_footers,
    release_line,
    release_major,
)

# A synthetic snapshot, literal. Iterations: OS\Releases\* is the release hierarchy,
# OS\Sprints\* the sprint board.
#   48100 Requirement (SRS), release 5.x
#     48213 Bug, sprint iteration, parent 48100 (via System.Parent)
#     48214 Task, own release iteration 6.1, parent 48100
#   48300 Feature, no iteration
#     48390 Requirement, iteration OS (root), parent 48300
#       48391 Task, sprint, parent 48390 (via Hierarchy-Reverse relation)
#   48500 Bug, Removed
#   48600 Bug, sprint, parent 48601, which is not in the snapshot
SNAPSHOT_JSON = r"""
{
  "schema": "workflow-automations/ado-snapshot",
  "version": 1,
  "producer": "synthetic",
  "captured_at": "2026-12-15T00:00:00+00:00",
  "source": {"base_url": "https://ado.example", "project": "OS", "query_id": "q-srs"},
  "roots": [48100, 48300],
  "omitted": [48700],
  "items": [
    {"id": 48100, "fields": {"System.WorkItemType": "Requirement", "System.State": "Active",
      "System.IterationPath": "OS\\Releases\\5.x", "System.Rev": 4}, "relations": []},
    {"id": 48213, "fields": {"System.WorkItemType": "Bug", "System.State": "Active",
      "System.IterationPath": "OS\\Sprints\\2026-25", "System.Parent": 48100,
      "System.Rev": 7}, "relations": []},
    {"id": 48214, "fields": {"System.WorkItemType": "Task", "System.State": "Active",
      "System.IterationPath": "OS\\Releases\\6.1", "System.Parent": 48100,
      "System.Rev": 2}, "relations": []},
    {"id": 48300, "fields": {"System.WorkItemType": "Feature", "System.State": "Active",
      "System.IterationPath": "OS", "System.Rev": 1}, "relations": []},
    {"id": 48390, "fields": {"System.WorkItemType": "Requirement", "System.State": "Active",
      "System.IterationPath": "OS", "System.Parent": 48300, "System.Rev": 3},
      "relations": []},
    {"id": 48391, "fields": {"System.WorkItemType": "Task", "System.State": "New",
      "System.IterationPath": "OS\\Sprints\\2026-25", "System.Rev": 1},
      "relations": [{"rel": "System.LinkTypes.Hierarchy-Reverse",
                     "url": "https://ado.example/_apis/wit/workItems/48390"}]},
    {"id": 48500, "fields": {"System.WorkItemType": "Bug", "System.State": "Removed",
      "System.IterationPath": "OS\\Sprints\\2026-24", "System.Rev": 9}, "relations": []},
    {"id": 48600, "fields": {"System.WorkItemType": "Bug", "System.State": "Active",
      "System.IterationPath": "OS\\Sprints\\2026-25", "System.Parent": 48601,
      "System.Rev": 1}, "relations": []}
  ],
  "linked": {"48800": {"System.Title": "only a label"}}
}
"""

RELEASES = ["OS\\Releases"]


@pytest.fixture
def snapshot_file(tmp_path: Path) -> Path:
    path = tmp_path / "srs.snapshot.json"
    path.write_text(SNAPSHOT_JSON, encoding="utf-8")
    return path


@pytest.fixture
def lookup(snapshot_file: Path) -> Snapshots:
    return Snapshots.load([snapshot_file])


def verdict(text: str, lookup: Snapshots | None = None, branch: str | None = None):
    options = Options(lookup=lookup, release_roots=RELEASES, branch=branch)
    return [(c.severity, c.rule) for c in check_message(text, options)]


# ---------------------------------------------------------------- acceptance cases

TODAY = """\
ipc: fail fast when a port queue is full

The queue now rejects a send when it holds 64 messages.

TFS: #48213
Change-Id: I8f3c2a9d0b6e4f1a7c5d3e2b1a0f9e8d7c6b5a43
"""

LIST = """\
ipc: share the queue limit

TFS: #48213, #48390
"""

SEVERAL = """\
ipc: fail fast when a port queue is full

TFS: #48213
TFS: #48390
Compat: additive
Change-Id: I8f3c2a9d0b6e4f1a7c5d3e2b1a0f9e8d7c6b5a43
"""

MISSING = """\
ipc: fail fast when a port queue is full

Change-Id: I8f3c2a9d0b6e4f1a7c5d3e2b1a0f9e8d7c6b5a43
"""

DUPLICATE = """\
ipc: fail fast when a port queue is full

TFS: #48213, #48390
TFS: #48213
"""

REMOVED = """\
ipc: revert the old limit

TFS: #48500
"""


def test_todays_footer_is_clean(lookup):
    assert verdict(TODAY, lookup) == []
    assert parse_footers(TODAY).tfs == [48213]


def test_list_footer_is_clean(lookup):
    assert verdict(LIST, lookup) == []
    assert parse_footers(LIST).tfs == [48213, 48390]


def test_several_trailers_and_compat(lookup):
    footers = parse_footers(SEVERAL)
    assert footers.tfs == [48213, 48390]
    assert footers.compat == ["additive"]
    assert verdict(SEVERAL, lookup) == []


def test_missing_footer():
    assert verdict(MISSING) == [(ERROR, "missing")]


def test_subject_only_message_has_no_trailers():
    assert verdict("TFS: #48213\n") == [(ERROR, "malformed"), (ERROR, "missing")]


UID = "0190b2c4-5e6f-7a1b-8c2d-3e4f5a6b7c8d"  # synthetic UUIDv7


@pytest.mark.parametrize(
    "spec_item",
    [
        f"Spec-Item: {UID}\nSpec-Item: 0190b2c4-5e70-7d2e-9f30-415263748596",
        "Spec-Item: not-a-uid",  # malformed: not this check's footer
        f"Spec-Item: {UID}\n  continued",
    ],
)
def test_spec_item_trailers_are_ignored(lookup, spec_item):
    text = TODAY.replace("TFS: #48213\n", f"TFS: #48213\n{spec_item}\n")
    assert check_message(text, Options(lookup=lookup)) == check_message(
        TODAY, Options(lookup=lookup)
    )
    assert parse_footers(text).tfs == [48213]


def test_footer_indented_under_spec_item_is_still_malformed():
    text = f"Fix\n\nSpec-Item: {UID}\n  TFS: #48213\n"
    assert verdict(text) == [("error", "malformed"), ("error", "missing")]


def test_duplicate_id_named_once_in_report(lookup):
    comments = check_message(DUPLICATE, Options(lookup=lookup))
    assert [(c.severity, c.rule, c.ids) for c in comments] == [(ERROR, "duplicate", (48213,))]
    assert "2 times" in comments[0].message


def test_duplicate_with_leading_zero(lookup):
    text = "fix\n\nTFS: #48213, #048213\n"
    assert verdict(text, lookup) == [(ERROR, "duplicate")]


def test_removed_item(lookup):
    assert verdict(REMOVED, lookup) == [(ERROR, "removed")]


MALFORMED = [
    "TFS #48213",  # no colon
    "TFS:#48213",  # no space
    "TFS : #48213",  # space before colon
    "TFS:  #48213",  # two spaces
    "TFS: 48213",  # no hash
    "TFS: #48213a",  # not digits
    "TFS: #48213,#48390",  # no space after comma
    "TFS: #48213 #48390",  # no comma
    "TFS: #48213, ",  # trailing comma (trailing space is trimmed)
    "TFS: #48213; #48390",  # wrong separator
    "TFS: AB#48213",  # ADO's GitHub form is not used with Gerrit
    "TFS: Fixes #48213",  # resolution keyword is not used
    "TFS:",  # empty
]


@pytest.mark.parametrize("trailer", MALFORMED)
def test_malformed_tfs_trailer(trailer):
    text = f"ipc: fix\n\n{trailer}\nChange-Id: I8f3c2a9d0b6e4f1a7c5d3e2b1a0f9e8d7c6b5a43\n"
    assert verdict(text) == [(ERROR, "malformed"), (ERROR, "missing")]


def test_malformed_beside_a_good_trailer_fails_the_whole_block(lookup):
    """As in git, one non-trailer line makes the last paragraph prose: nothing passes."""
    text = "ipc: fix\n\nTFS: #48213\nTFS #48390\n"
    assert verdict(text, lookup) == [(ERROR, "malformed"), (ERROR, "malformed"), (ERROR, "missing")]


def test_lowercase_key_is_a_trailer_as_in_git_and_abnf(lookup):
    assert verdict("ipc: fix\n\ntfs: #48213\n", lookup) == []


TRAILER_IN_BODY = """\
ipc: fix

TFS: #48213

Reviewed in the design meeting.
"""


def test_tfs_line_above_the_last_paragraph_is_not_a_trailer():
    assert verdict(TRAILER_IN_BODY) == [(ERROR, "malformed"), (ERROR, "missing")]


PROSE = """\
ipc: move TFS mirror docs

TFS migration notes are in the wiki.

TFS: #48213
"""


def test_prose_mentioning_tfs_is_not_a_trailer(lookup):
    assert verdict(PROSE, lookup) == []


COMMENTED = """\
ipc: fix

TFS: #48213
# Please enter the commit message for your changes.
# TFS: #1
# ------------------------ >8 ------------------------
diff --git a/x b/x
TFS: #2
"""


def test_comments_and_scissors_are_ignored(lookup):
    assert parse_footers(COMMENTED).tfs == [48213]
    assert verdict(COMMENTED, lookup) == []


def test_crlf_message(lookup):
    assert verdict(TODAY.replace("\n", "\r\n"), lookup) == []


def test_continuation_of_tfs_is_malformed():
    text = "ipc: fix\n\nTFS: #48213,\n #48390\n"
    assert (ERROR, "malformed") in verdict(text)


@pytest.mark.parametrize(
    "line", ["Compat: Breaking", "Compat: none", "Compat:additive", "Compat: additive, breaking"]
)
def test_malformed_compat(line):
    assert verdict(f"ipc: fix\n\nTFS: #48213\n{line}\n") == [(ERROR, "malformed")]


def test_two_compat_trailers():
    text = "ipc: fix\n\nTFS: #48213\nCompat: additive\nCompat: additive\n"
    assert verdict(text) == [(ERROR, "compat")]


def test_breaking_rejected_on_release_line_only():
    text = "ipc: fix\n\nTFS: #48213\nCompat: breaking\n"
    assert verdict(text, branch="os-a/5.x") == [(ERROR, "compat")]
    assert verdict(text, branch="main") == []


def test_spec_change():
    good = "ipc: fix\n\nTFS: #48213\nSpec-Change: I0a1b2c3d\n"
    assert parse_footers(good).spec_changes == ["I0a1b2c3d"]
    assert verdict(good) == []
    bad = "ipc: fix\n\nTFS: #48213\nSpec-Change: two refs\n"
    assert verdict(bad) == [(ERROR, "malformed")]


# Review of 332ebb4, P1: misplaced or malformed Compat and Spec-Change.

COMPAT_ABOVE_TRAILERS = """\
Fix

Compat: breaking

TFS: #48213
"""

COMPAT_NO_COLON = """\
Fix

TFS: #48213
Compat breaking
"""

SPEC_CHANGE_NO_COLON = """\
Fix

TFS: #48213
Spec-Change I0a1b2c3d
"""

SPEC_CHANGE_IN_BODY = """\
Fix

Spec-Change: I0a1b2c3d

TFS: #48213
"""

COMPAT_PROSE = """\
ipc: document the queue limit

Compat breaking changes are listed in the release notes.
Compatibility is unchanged for existing clients.
Spec changes follow later.

TFS: #48213
"""


def test_compat_above_the_trailer_block_fails_on_a_release_line(lookup):
    comments = check_message(COMPAT_ABOVE_TRAILERS, Options(lookup=lookup, branch="os-a/5.x"))
    assert [(c.severity, c.rule) for c in comments] == [(ERROR, "malformed")]
    assert "line 3" in comments[0].message and "Compat" in comments[0].message


def test_compat_without_colon_fails(lookup):
    comments = check_message(COMPAT_NO_COLON, Options(lookup=lookup, branch="os-a/5.x"))
    # Git reads no trailers from that paragraph, so TFS is gone too.
    assert [(c.severity, c.rule) for c in comments] == [
        (ERROR, "malformed"),
        (ERROR, "malformed"),
        (ERROR, "missing"),
    ]
    assert "line 4 ('Compat breaking') is not a trailer" in comments[0].message
    assert "Compat line 'Compat breaking'" in comments[1].message


def test_spec_change_without_colon_or_in_body_fails(lookup):
    assert (ERROR, "malformed") in verdict(SPEC_CHANGE_NO_COLON, lookup)
    assert verdict(SPEC_CHANGE_IN_BODY, lookup) == [(ERROR, "malformed")]


def test_prose_starting_with_compat_or_spec_is_not_a_footer(lookup):
    assert verdict(COMPAT_PROSE, lookup, branch="os-a/5.x") == []


def test_trailer_with_a_mistyped_key_inside_the_block():
    text = "Fix\n\nTFS: #48213\nCompatibility: additive\n"
    assert verdict(text) == [(ERROR, "malformed")]


# Re-review of c5d3679, P1: a footer folded into an unrelated trailer.

INDENTED_COMPAT = """\
Fix

TFS: #48213
Change-Id: I1
 Compat: breaking
"""

INDENTED_TFS = """\
Fix

Change-Id: I1
\tTFS: #48213
"""

MULTILINE_TRAILER = """\
Fix

TFS: #48213
Co-authored-by: A Person
  <a@example.invalid>
Change-Id: I1
"""


def test_indented_compat_under_another_trailer_fails(lookup):
    comments = check_message(INDENTED_COMPAT, Options(lookup=lookup, branch="os-a/5.x"))
    assert [(c.severity, c.rule) for c in comments] == [(ERROR, "malformed")]
    assert "line 5" in comments[0].message and "indented" in comments[0].message


def test_indented_tfs_under_another_trailer_fails():
    assert verdict(INDENTED_TFS) == [(ERROR, "malformed"), (ERROR, "missing")]


def test_multiline_unrelated_trailer_stays_valid(lookup):
    assert parse_footers(MULTILINE_TRAILER).tfs == [48213]
    assert verdict(MULTILINE_TRAILER, lookup, branch="os-a/5.x") == []


# Re-review of 1e923bc, P1: git's patch divider ends the message.

AFTER_DIVIDER = """\
Fix

---

TFS: #48213
"""

AFTER_DIVIDER_NOTES = """\
Fix

--- notes
TFS: #48213
"""

BEFORE_DIVIDER = """\
Fix

TFS: #48213

---
Compat: breaking
"""

FOUR_DASHES = """\
Fix

----

TFS: #48213
"""


def test_tfs_after_the_patch_divider_is_not_credited():
    for text in (AFTER_DIVIDER, AFTER_DIVIDER_NOTES):
        assert parse_footers(text).tfs == []
        comments = check_message(text, Options())
        assert [c.rule for c in comments] == ["malformed", "missing"]
        assert "below git's patch divider" in comments[0].message


def test_valid_tfs_before_the_divider_counts_and_a_compat_after_it_is_flagged(lookup):
    assert parse_footers(BEFORE_DIVIDER).tfs == [48213]
    comments = check_message(BEFORE_DIVIDER, Options(lookup=lookup, branch="os-a/5.x"))
    assert [(c.severity, c.rule) for c in comments] == [(ERROR, "malformed")]
    assert "line 6" in comments[0].message and "line 5" in comments[0].message


def test_four_dashes_are_not_a_divider(lookup):
    assert verdict(FOUR_DASHES, lookup) == []


# Review of 332ebb4, P2: the trailer block is decided as git decides it.

MIXED_LAST_PARAGRAPH = """\
Fix

TFS: #48213
Body prose
"""

SIGNED_OFF_MIXED = """\
Fix

TFS: #48213
Signed-off-by: A Person <a@example.invalid>
Body prose
"""


def test_mixed_last_paragraph_is_prose_as_in_git():
    assert parse_footers(MIXED_LAST_PARAGRAPH).tfs == []
    comments = check_message(MIXED_LAST_PARAGRAPH, Options())
    assert [c.rule for c in comments] == ["malformed", "missing"]
    assert "line 4 ('Body prose') is not a trailer" in comments[0].message


def test_git_generated_trailer_allows_a_quarter_rule():
    assert parse_footers(SIGNED_OFF_MIXED).tfs == [48213]


GIT_COMPARISON = [
    TODAY,
    LIST,
    SEVERAL,
    MISSING,
    DUPLICATE,
    REMOVED,
    TRAILER_IN_BODY,
    PROSE,
    COMMENTED,
    COMPAT_ABOVE_TRAILERS,
    COMPAT_NO_COLON,
    SPEC_CHANGE_NO_COLON,
    SPEC_CHANGE_IN_BODY,
    COMPAT_PROSE,
    MIXED_LAST_PARAGRAPH,
    SIGNED_OFF_MIXED,
    INDENTED_COMPAT,
    INDENTED_TFS,
    AFTER_DIVIDER,
    AFTER_DIVIDER_NOTES,
    BEFORE_DIVIDER,
    FOUR_DASHES,
    "--- Fix\n\nTFS: #48213\n",
    "Fix\n\nTFS: #48213\n---\nTFS: #48390\n",
    MULTILINE_TRAILER,
    "TFS: #48213\n",
    "Fix\n\nTFS: #48213, #048213\n",
    "Fix\n\ntfs: #48213\n",
    "Fix\n\nTFS: #48213,\n #48390\n",
    "Fix\n\nTFS: #48213\nTFS #48390\n",
    "Fix\n\n  TFS: #48213\n",
    *[
        f"Fix\n\n{trailer}\nChange-Id: I8f3c2a9d0b6e4f1a7c5d3e2b1a0f9e8d7c6b5a43\n"
        for trailer in MALFORMED
    ],
]


def _git_tfs_ids(text: str, cwd: Path) -> list[int] | None:
    """TFS IDs from `git interpret-trailers --parse`, if git parses them as written."""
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
    ids: list[int] = []
    for line in out.splitlines():
        key, _, value = line.partition(":")
        if key.lower() == "tfs":
            ids.extend(int(ref) for ref in re.findall(r"#(\d+)", value))
    return ids


@pytest.mark.parametrize("text", GIT_COMPARISON)
def test_accepted_tfs_references_match_git(text, tmp_path):
    """Every ID the checker accepts, git parses as a TFS trailer; when git parses a
    TFS reference the checker does not accept, the checker reports an error."""
    git_ids = _git_tfs_ids(text, tmp_path)
    ours = parse_footers(text).tfs
    assert set(ours) <= set(git_ids)
    if set(git_ids) - set(ours) or not ours:
        assert has_errors(check_message(text, Options()))


# ---------------------------------------------------------------- lookup


def test_unknown_omitted_and_label_only_ids(lookup):
    text = "ipc: fix\n\nTFS: #1, #48700, #48800\n"
    comments = check_message(text, Options(lookup=lookup))
    assert [(c.rule, c.ids) for c in comments] == [
        ("unknown", (1,)),
        ("unknown", (48700,)),
        ("unknown", (48800,)),
    ]
    assert "not returned by ADO" in comments[1].message
    assert "state is unknown" in comments[2].message


def test_higher_revision_wins_in_either_order(tmp_path, snapshot_file):
    newer = json.loads(SNAPSHOT_JSON)
    newer["items"] = [
        {
            "id": 48213,
            "fields": {
                "System.WorkItemType": "Bug",
                "System.State": "Removed",
                "System.IterationPath": "OS\\Sprints\\2026-25",
                "System.Rev": 8,
            },
            "relations": [],
        }
    ]
    newer_file = tmp_path / "newer.json"
    newer_file.write_text(json.dumps(newer), encoding="utf-8")
    for order in ([snapshot_file, newer_file], [newer_file, snapshot_file]):
        assert verdict(TODAY, Snapshots.load(order)) == [(ERROR, "removed")]


# Review of 332ebb4, P1: snapshot order never decides a verdict.


def _snapshot(
    tmp_path: Path, name: str, records: list[dict], base_url="https://ado.example"
) -> Path:
    doc = json.loads(SNAPSHOT_JSON)
    doc["source"]["base_url"] = base_url
    doc["items"] = records
    path = tmp_path / name
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path


def _record(state: str | None, rev: int, wi_id: int = 1) -> dict:
    fields = {"System.WorkItemType": "Bug", "System.IterationPath": "OS", "System.Rev": rev}
    if state is not None:
        fields["System.State"] = state
    return {"id": wi_id, "fields": fields, "relations": []}


ONE = "Fix\n\nTFS: #1\n"


def test_conflicting_records_at_the_highest_revision_fail_in_both_orders(tmp_path):
    active = _snapshot(tmp_path, "a.json", [_record("Active", 3)])
    removed = _snapshot(tmp_path, "b.json", [_record("Removed", 3)])
    for order in ([active, removed], [removed, active]):
        comments = check_message(ONE, Options(lookup=Snapshots.load(order)))
        assert [(c.rule, c.ids) for c in comments] == [("conflict", (1,))]
        assert "System.State" in comments[0].message


def test_newer_unambiguous_revision_wins_over_an_old_conflict(tmp_path):
    a = _snapshot(tmp_path, "a.json", [_record("Active", 3)])
    b = _snapshot(tmp_path, "b.json", [_record("Removed", 3)])
    c = _snapshot(tmp_path, "c.json", [_record("Active", 4)])
    for order in ([a, b, c], [c, b, a], [b, c, a]):
        assert verdict(ONE, Snapshots.load(order)) == []


def test_identical_records_at_one_revision_do_not_conflict(tmp_path):
    a = _snapshot(tmp_path, "a.json", [_record("Active", 3)])
    b = _snapshot(tmp_path, "b.json", [_record("Active", 3)])
    assert verdict(ONE, Snapshots.load([a, b])) == []


def test_record_without_state_fails_closed(tmp_path):
    path = _snapshot(tmp_path, "a.json", [_record(None, 3)])
    comments = check_message(ONE, Options(lookup=Snapshots.load([path])))
    assert [(c.rule, c.ids) for c in comments] == [("unknown", (1,))]
    assert "no System.State" in comments[0].message


def test_conflicting_parent_gives_release_advice_not_a_guess(tmp_path):
    srs = {
        "id": 2,
        "fields": {"System.WorkItemType": "Requirement", "System.State": "Active", "System.Rev": 1},
        "relations": [],
    }
    bug = _record("Active", 1)
    bug["fields"]["System.Parent"] = 2
    srs_5 = json.loads(json.dumps(srs))
    srs_5["fields"]["System.IterationPath"] = "OS\\Releases\\5.x"
    srs_6 = json.loads(json.dumps(srs))
    srs_6["fields"]["System.IterationPath"] = "OS\\Releases\\6.x"
    a = _snapshot(tmp_path, "a.json", [bug, srs_5])
    b = _snapshot(tmp_path, "b.json", [srs_6])
    comments = check_message(
        ONE, Options(lookup=Snapshots.load([a, b]), release_roots=RELEASES, branch="os-a/6.x")
    )
    assert [(c.severity, c.rule) for c in comments] == [(ADVICE, "release")]
    assert "disagree on parent #2" in comments[0].message


def test_snapshots_from_different_collections_are_refused(tmp_path):
    a = _snapshot(tmp_path, "a.json", [_record("Active", 3)])
    b = _snapshot(tmp_path, "b.json", [_record("Active", 3)], base_url="https://other.example")
    with pytest.raises(CollectionError, match="different ADO collections"):
        Snapshots.load([a, b])
    msg = tmp_path / "msg"
    msg.write_text(ONE, encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main(["footer", str(msg), "--snapshot", str(a), "--snapshot", str(b)])
    assert exc.value.code == 2


def test_collection_url_compares_without_case_or_trailing_slash(tmp_path):
    a = _snapshot(tmp_path, "a.json", [_record("Active", 3)], base_url="https://ADO.example/")
    b = _snapshot(tmp_path, "b.json", [_record("Active", 3)])
    assert verdict(ONE, Snapshots.load([a, b])) == []


def test_snapshot_without_collection_is_refused_when_combining(tmp_path):
    a = _snapshot(tmp_path, "a.json", [_record("Active", 3)], base_url="")
    b = _snapshot(tmp_path, "b.json", [_record("Active", 3)])
    with pytest.raises(CollectionError, match="no source.base_url"):
        Snapshots.load([a, b])


# ---------------------------------------------------------------- release attribution


def test_bug_under_srs_in_5x_on_6x_gives_one_advice_and_exit_0(snapshot_file, capsys, monkeypatch):
    """The acceptance case: sprint iteration ignored, the parent SRS decides."""
    comments = check_message(
        TODAY,
        Options(lookup=Snapshots.load([snapshot_file]), release_roots=RELEASES, branch="os-a/6.x"),
    )
    assert [(c.severity, c.rule, c.ids) for c in comments] == [(ADVICE, "release", (48213,))]
    assert "release 5" in comments[0].message and "via Requirement #48100" in comments[0].message

    monkeypatch.setattr("sys.stdin", io.StringIO(TODAY))
    code = main(
        [
            "footer",
            "-",
            "--snapshot",
            str(snapshot_file),
            "--release-iterations",
            "OS\\Releases",
            "--branch",
            "os-a/6.x",
        ]
    )
    out = capsys.readouterr().out
    assert code == 0
    assert out.count("advice:") == 1 and "error:" not in out


def test_same_line_is_quiet(lookup):
    assert verdict(TODAY, lookup, branch="os-a/5.x") == []


def test_trunk_never_gets_release_advice(lookup):
    """Upstream first: a 5.x fix lands on trunk before it is cherry-picked."""
    assert verdict(TODAY, lookup, branch="main") == []


def test_own_release_iteration_beats_the_parent(lookup):
    text = "ipc: fix\n\nTFS: #48214\n"
    assert verdict(text, lookup, branch="os-a/6.x") == []
    assert verdict(text, lookup, branch="os-a/5.x") == [(ADVICE, "release")]


def test_walk_stops_at_the_srs(lookup):
    """48391's parent SRS 48390 has no release iteration; its Feature is not consulted."""
    comments = check_message(
        "ipc: fix\n\nTFS: #48391\n",
        Options(lookup=lookup, release_roots=RELEASES, branch="os-a/6.x"),
    )
    assert [(c.severity, c.rule) for c in comments] == [(ADVICE, "release")]
    assert "up to SRS #48390" in comments[0].message


def test_parent_outside_snapshot_is_advice(lookup):
    comments = check_message(
        "ipc: fix\n\nTFS: #48600\n",
        Options(lookup=lookup, release_roots=RELEASES, branch="os-a/6.x"),
    )
    assert [(c.severity, c.rule) for c in comments] == [(ADVICE, "release")]
    assert "#48601" in comments[0].message


def test_release_helpers():
    assert release_line("os-a/6.x") == ("os-a", "6")
    assert release_line("refs/heads/os-b/05.x") == ("os-b", "5")
    assert release_line("main") is None
    assert release_line("os-a/6.1") is None
    assert release_major("OS\\Releases\\5.x") == "5"
    assert release_major("OS\\Releases\\os-a\\5.3") == "5"
    assert release_major("OS\\Releases\\Q3") is None


# ---------------------------------------------------------------- command line


def test_cli_hook_mode_fails_on_missing_footer(tmp_path, capsys):
    msg = tmp_path / "COMMIT_EDITMSG"
    msg.write_text(MISSING, encoding="utf-8")
    assert main(["footer", str(msg)]) == 1
    captured = capsys.readouterr()
    assert "error: [missing]" in captured.out
    assert "IDs not checked" in captured.err


def test_cli_json(tmp_path, snapshot_file, capsys):
    msg = tmp_path / "msg"
    msg.write_text(REMOVED, encoding="utf-8")
    assert main(["footer", str(msg), "--snapshot", str(snapshot_file), "--format", "json"]) == 1
    data = json.loads(capsys.readouterr().out)
    assert data == [
        {
            "severity": "error",
            "rule": "removed",
            "message": "#48500 (Bug) is Removed",
            "ids": [48500],
        }
    ]


def test_cli_bad_snapshot_is_usage_error(tmp_path):
    msg = tmp_path / "msg"
    msg.write_text(TODAY, encoding="utf-8")
    bad = tmp_path / "bad.json"
    bad.write_text("{}", encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main(["footer", str(msg), "--snapshot", str(bad)])
    assert exc.value.code == 2


def test_cli_release_iterations_need_a_snapshot(tmp_path):
    msg = tmp_path / "msg"
    msg.write_text(TODAY, encoding="utf-8")
    with pytest.raises(SystemExit) as exc:
        main(["footer", str(msg), "--release-iterations", "OS\\Releases"])
    assert exc.value.code == 2


def test_message_file_is_not_modified(tmp_path):
    msg = tmp_path / "msg"
    msg.write_text(MISSING, encoding="utf-8")
    main(["footer", str(msg)])
    assert msg.read_text(encoding="utf-8") == MISSING
