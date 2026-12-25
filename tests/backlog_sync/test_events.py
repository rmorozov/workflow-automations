"""backlog-sync events: stage events for cycle time on synthetic git histories (BS-023)."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from workflow_automations.backlog_sync import events as events_module
from workflow_automations.backlog_sync.cli import main
from workflow_automations.backlog_sync.gate import QUEUE_HEADER

UID = "0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b11"
UID_B = "0193a5f2-7c1e-7b3a-9d40-2f6e1c8a4b12"
SRS = "spec/features/FEAT-IPC-PORTS/SRS-IPC-0412.md"
SRS_B = "spec/features/FEAT-IPC-PORTS/SRS-IPC-0413.md"
SHA_A = "a" * 64
SHA_B = "b" * 64
SHA_C = "c" * 64

READY = """\
---
uid: {uid}
number: {number}
type: Requirement
parent: "[[FEAT-IPC-PORTS]]"
tier: open
template: {template}
title: Port capacity for Acme Corp
---

<!-- field: Description -->
## Scope
Kernel IPC ports, all products that include `kernel.ipc.ports`.

## Preconditions
A port exists and the sender holds a send right.

## Behaviour
A port queue holds at most `PORT_MAX_MSGS` messages.

## Failure cases
A send to a full port fails with `E_PORT_FULL`.

<!-- field: AcceptanceCriteria -->
- AC-1: A send to a full port fails with `E_PORT_FULL` without blocking the sender.

## Verification
- Test case [[TC-IPC-0981]], run on every build.
"""
FAILURES = "## Failure cases\nA send to a full port fails with `E_PORT_FULL`.\n\n"
STUB = """\
---
uid: {uid}
number: SRS-IPC-0412
type: Requirement
stub: mirror
tier: restricted
---
"""


def srs(
    uid: str = UID, number: str = "SRS-IPC-0412", template: str = "srs-ready@1", ready=True
) -> str:
    text = READY.format(uid=uid, number=number, template=template)
    return text if ready else text.replace(FAILURES, "")


class Repo:
    """A git repository holding the open tree in ``open/`` and the restricted one in
    ``restricted/``, with commits at chosen committer times."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.minute = 0
        path.mkdir(parents=True)
        self.git("init", "-q", "-b", "main")
        (path / "open").mkdir()
        (path / "restricted").mkdir()

    def git(self, *args: str, env: dict[str, str] | None = None) -> str:
        return subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=t@example.invalid", *args],
            cwd=self.path,
            check=True,
            capture_output=True,
            text=True,
            env={**os.environ, **(env or {})},
        ).stdout

    def commit(self, files: dict[str, str | None], minute: int | None = None) -> tuple[str, str]:
        """Write (or, for None, delete) files; returns (sha, committer time in UTC). The
        commit is a minute after the previous one unless ``minute`` says otherwise."""
        for rel, text in files.items():
            path = self.path / rel
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text, encoding="utf-8")
        self.minute = self.minute + 1 if minute is None else minute
        self.git("add", "-A")
        self.git(
            "commit", "-q", "--allow-empty", "-m", f"change {self.minute}", env=self.stamp()
        )  # fmt: skip
        return self.git("rev-parse", "HEAD").strip(), self.when()

    def when(self) -> str:
        return f"2026-12-20T10:{self.minute:02d}:00Z"

    def stamp(self) -> dict[str, str]:
        stamp = f"2026-12-20T10:{self.minute:02d}:00+00:00"
        return {"GIT_AUTHOR_DATE": stamp, "GIT_COMMITTER_DATE": stamp}


@pytest.fixture
def repo(tmp_path: Path) -> Repo:
    return Repo(tmp_path / "spec-repo")


def run(tmp: Path, repo: Repo | None, *extra: str, at: str = "2026-12-21T09:00:00Z") -> int:
    argv = ["events", "--out", str(tmp / "private/events.jsonl"), "--at", at]
    if repo is not None:
        argv += ["--open", str(repo.path / "open"), "--restricted", str(repo.path / "restricted")]
    return main([*argv, *extra])


def lines(tmp: Path) -> list[dict]:
    text = (tmp / "private/events.jsonl").read_text(encoding="utf-8").splitlines()
    assert json.loads(text[0]) == {
        "schema": "workflow-automations/value-stream-events",
        "version": 1,
    }
    return [json.loads(line) for line in text[1:]]


def kinds(tmp: Path, uid: str = UID) -> list[str]:
    return [e["kind"] for e in lines(tmp) if e["uid"] == uid]


# --- readiness --------------------------------------------------------------------------


def test_ready_lost_and_ready_again_gives_three_dated_events(tmp_path: Path, repo: Repo) -> None:
    c1, t1 = repo.commit({f"open/{SRS}": srs()})
    c2, t2 = repo.commit({f"open/{SRS}": srs(ready=False)})
    c3, t3 = repo.commit({f"open/{SRS}": srs()})
    assert run(tmp_path, repo) == 0
    got = [(e["kind"], e["at"], e["at_source"], e["evidence"]) for e in lines(tmp_path)]

    def ev(commit: str) -> dict:
        return {"template": "srs-ready@1", "tree": "open", "commit": commit}

    assert got == [
        ("readiness_passed", t1, "commit", ev(c1)),
        ("readiness_lost", t2, "commit", ev(c2)),
        ("readiness_passed", t3, "commit", ev(c3)),
    ]


def test_staying_ready_over_three_commits_is_one_event_at_the_first(
    tmp_path: Path, repo: Repo
) -> None:
    c1, t1 = repo.commit({f"open/{SRS}": srs()})
    repo.commit({f"open/{SRS}": srs().replace("every build", "every nightly build")})
    repo.commit({"open/README.md": "not an item\n"})
    repo.commit({f"open/{SRS}": srs().replace("Kernel IPC", "Kernel IPC message")})
    assert run(tmp_path, repo) == 0
    assert [(e["kind"], e["at"], e["evidence"]["commit"]) for e in lines(tmp_path)] == [
        ("readiness_passed", t1, c1)
    ]


def test_intake_only_srs_gives_no_event(tmp_path: Path, repo: Repo) -> None:
    repo.commit({f"open/{SRS}": srs(template="srs-intake@1")})
    repo.commit({f"open/{SRS}": srs(template="srs-intake@1", ready=False)})
    assert run(tmp_path, repo) == 0
    assert lines(tmp_path) == []


def test_item_that_becomes_a_stub_or_disappears_loses_nothing(tmp_path: Path, repo: Repo) -> None:
    repo.commit({f"open/{SRS}": srs()})
    # Held by the gate: the open tree keeps only a mirror stub, the full file moves.
    repo.commit({f"open/{SRS}": None, f"open/spec/stubs/{UID}.md": STUB.format(uid=UID)})
    repo.commit({f"open/spec/stubs/{UID}.md": None})
    repo.commit({f"restricted/{SRS}": srs()})  # still ready: no new event
    assert run(tmp_path, repo) == 0
    assert kinds(tmp_path) == ["readiness_passed"]


def test_rerun_is_byte_identical_and_later_commits_are_appended(tmp_path: Path, repo: Repo) -> None:
    repo.commit({f"open/{SRS}": srs()})
    repo.commit({f"restricted/{SRS_B}": srs(UID_B, "SRS-IPC-0413", ready=False)})
    queue = write_queue(tmp_path, [(UID, "pending", SHA_A, SHA_B, "4")])
    assert run(tmp_path, repo, "--queue", str(queue)) == 0
    first = (tmp_path / "private/events.jsonl").read_bytes()
    assert run(tmp_path, repo, "--queue", str(queue), at="2026-12-22T09:00:00Z") == 0
    assert (tmp_path / "private/events.jsonl").read_bytes() == first

    c3, _ = repo.commit({f"restricted/{SRS_B}": srs(UID_B, "SRS-IPC-0413")})
    assert run(tmp_path, repo, "--queue", str(queue)) == 0
    after = (tmp_path / "private/events.jsonl").read_bytes()
    assert after.startswith(first)
    assert [(e["uid"], e["kind"], e["evidence"].get("commit")) for e in lines(tmp_path)][-1] == (
        UID_B,
        "readiness_passed",
        c3,
    )


def test_return_to_an_earlier_state_after_a_run_is_recorded(tmp_path: Path, repo: Repo) -> None:
    repo.commit({f"open/{SRS}": srs()})
    assert run(tmp_path, repo) == 0
    repo.commit({f"open/{SRS}": srs(ready=False)})
    assert run(tmp_path, repo) == 0
    repo.commit({f"open/{SRS}": srs()})
    assert run(tmp_path, repo) == 0
    assert run(tmp_path, repo) == 0
    assert kinds(tmp_path) == ["readiness_passed", "readiness_lost", "readiness_passed"]


# --- gate holds -------------------------------------------------------------------------


def write_queue(tmp: Path, rows: list[tuple[str, str, str, str, str]], name="queue.tsv") -> Path:
    """Rows of (uid, status, fields_sha256, inputs_sha256, policy_version); the rest of
    each row quotes what a real queue may quote: a number, rules and matched words."""
    out = ["\t".join(QUEUE_HEADER)]
    for uid, status, fields_sha, inputs_sha, version in rows:
        cells = [uid, "SRS-IPC-0412", "open", status, "codename,alias-name-remains",
                 "Description", "Bluebird,Acme Corp", fields_sha, inputs_sha, version]  # fmt: skip
        out.append("\t".join(cells))
    path = tmp / name
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return path


def write_decisions(tmp: Path, rows: list[tuple[str, str, str, str, str]]) -> Path:
    out = ["uid\tdecision\tfields_sha256\tinputs_sha256\tpolicy_version"]
    out += ["\t".join(r) for r in rows]
    path = tmp / "decisions.tsv"
    path.write_text("\n".join(out) + "\n", encoding="utf-8")
    return path


def gate(tmp: Path, queue: Path, decisions: Path | None = None, at: str = "") -> int:
    extra = ["--queue", str(queue)] + (["--decisions", str(decisions)] if decisions else [])
    return run(tmp, None, *extra, at=at or "2026-12-21T09:00:00Z")


def test_approved_srs_whose_description_changes_is_queued_again(tmp_path: Path) -> None:
    assert gate(tmp_path, write_queue(tmp_path, [(UID, "pending", SHA_A, SHA_B, "4")])) == 0
    decisions = write_decisions(tmp_path, [(UID, "export", SHA_A, SHA_B, "4")])
    empty = write_queue(tmp_path, [], "empty.tsv")
    assert gate(tmp_path, empty, decisions, "2026-12-21T10:00:00Z") == 0
    assert gate(tmp_path, empty, decisions, "2026-12-21T11:00:00Z") == 0  # nothing new
    stale = write_queue(tmp_path, [(UID, "stale", SHA_C, SHA_B, "4")], "stale.tsv")
    assert gate(tmp_path, stale, decisions, "2026-12-21T12:00:00Z") == 0
    got = [(e["kind"], e["at"], e["at_source"], e["evidence"]) for e in lines(tmp_path)]
    hold = {"policy_version": "4", "fields_sha256": SHA_A, "inputs_sha256": SHA_B}
    assert got == [
        ("gate_queued", "2026-12-21T09:00:00Z", "observed", hold),
        ("gate_decided", "2026-12-21T10:00:00Z", "observed", {**hold, "decision": "export"}),
        ("gate_queued", "2026-12-21T12:00:00Z", "observed", {**hold, "fields_sha256": SHA_C}),
    ]


def test_fixed_hard_hit_is_cleared_with_the_digests_of_the_hold(tmp_path: Path) -> None:
    assert gate(tmp_path, write_queue(tmp_path, [(UID, "hard", SHA_A, SHA_B, "4")])) == 0
    empty = write_queue(tmp_path, [], "empty.tsv")
    assert gate(tmp_path, empty, at="2026-12-21T10:00:00Z") == 0
    assert gate(tmp_path, empty, at="2026-12-21T11:00:00Z") == 0
    assert [(e["kind"], e["evidence"]) for e in lines(tmp_path)] == [
        ("gate_queued", {"policy_version": "4", "fields_sha256": SHA_A, "inputs_sha256": SHA_B}),
        ("gate_cleared", {"policy_version": "4", "fields_sha256": SHA_A, "inputs_sha256": SHA_B}),
    ]


def test_refused_decision_stays_queued_across_reruns(tmp_path: Path) -> None:
    queue = write_queue(tmp_path, [(UID, "refused", SHA_A, SHA_B, "4")])
    decisions = write_decisions(tmp_path, [(UID, "export", SHA_A, SHA_B, "4")])
    for hour in ("09", "10", "11"):
        assert gate(tmp_path, queue, decisions, f"2026-12-21T{hour}:00:00Z") == 0
    assert kinds(tmp_path) == ["gate_queued"]


def test_policy_version_change_alone_is_a_new_hold(tmp_path: Path) -> None:
    assert gate(tmp_path, write_queue(tmp_path, [(UID, "pending", SHA_A, SHA_B, "4")])) == 0
    bumped = write_queue(tmp_path, [(UID, "pending", SHA_A, SHA_B, "5")], "bumped.tsv")
    assert gate(tmp_path, bumped, at="2026-12-21T10:00:00Z") == 0
    assert [e["evidence"]["policy_version"] for e in lines(tmp_path)] == ["4", "5"]


def test_no_title_text_alias_or_matched_word_is_in_the_file(tmp_path: Path, repo: Repo) -> None:
    repo.commit({f"open/{SRS}": srs()})
    queue = write_queue(tmp_path, [(UID, "pending", SHA_A, SHA_B, "4")])
    assert run(tmp_path, repo, "--queue", str(queue)) == 0
    text = (tmp_path / "private/events.jsonl").read_text(encoding="utf-8").lower()
    for word in ("acme", "bluebird", "client-a", "port capacity", "codename", "description",
                 "srs-ipc-0412", "kernel"):  # fmt: skip
        assert word not in text, word
    assert {e["kind"] for e in lines(tmp_path)} == {"readiness_passed", "gate_queued"}


# --- the file ---------------------------------------------------------------------------


def test_crash_while_appending_leaves_the_previous_file_readable(
    tmp_path: Path, monkeypatch, capsys
) -> None:
    assert gate(tmp_path, write_queue(tmp_path, [(UID, "pending", SHA_A, SHA_B, "4")])) == 0
    before = (tmp_path / "private/events.jsonl").read_bytes()

    def crash(src, dst):
        raise OSError("disk went away")

    monkeypatch.setattr(events_module.os, "replace", crash)
    queue = write_queue(tmp_path, [(UID, "pending", SHA_C, SHA_B, "4")], "q2.tsv")
    assert gate(tmp_path, queue, at="2026-12-21T10:00:00Z") == 3
    assert "previous file is unchanged" in capsys.readouterr().err
    assert (tmp_path / "private/events.jsonl").read_bytes() == before
    assert [p.name for p in (tmp_path / "private").iterdir()] == ["events.jsonl"]
    monkeypatch.undo()
    assert gate(tmp_path, queue, at="2026-12-21T10:00:00Z") == 0
    assert kinds(tmp_path) == ["gate_queued", "gate_queued"]


@pytest.mark.parametrize("marker", ["spec", "test-cases", "products.yaml"])
def test_out_inside_an_item_tree_is_refused(tmp_path: Path, marker: str, capsys) -> None:
    tree = tmp_path / "tree"
    (tree / "sub").mkdir(parents=True)
    if marker.endswith(".yaml"):
        (tree / marker).write_text("{}\n")
    else:
        (tree / marker).mkdir()
    queue = write_queue(tmp_path, [(UID, "pending", SHA_A, SHA_B, "4")])
    code = main(["events", "--out", str(tree / "sub/events.jsonl"), "--queue", str(queue)])
    assert code == 3
    assert not (tree / "sub/events.jsonl").exists()
    assert "inside the item tree" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("content", "message"),
    [
        ('{"schema": "other", "version": 1}\n', "not a workflow-automations"),
        ("", "empty"),
        (
            '{"schema": "workflow-automations/value-stream-events", "version": 1}\n{oops\n',
            "not JSON",
        ),
    ],
)
def test_foreign_or_broken_events_file_is_refused(
    tmp_path: Path, content: str, message: str, capsys
) -> None:
    (tmp_path / "private").mkdir()
    (tmp_path / "private/events.jsonl").write_text(content)
    assert gate(tmp_path, write_queue(tmp_path, [(UID, "pending", SHA_A, SHA_B, "4")])) == 3
    assert (tmp_path / "private/events.jsonl").read_text() == content
    assert message in capsys.readouterr().err


def test_bad_inputs_are_refused(tmp_path: Path, capsys) -> None:
    bad_queue = tmp_path / "bad.tsv"
    bad_queue.write_text("uid\tstatus\n")
    assert gate(tmp_path, bad_queue) == 3
    queue = write_queue(tmp_path, [])
    assert run(tmp_path, None, "--decisions", str(write_decisions(tmp_path, []))) == 3
    assert run(tmp_path, None) == 3
    assert gate(tmp_path, queue, at="yesterday") == 3
    assert not (tmp_path / "private/events.jsonl").exists()
    err = capsys.readouterr().err
    assert "not a review-queue.tsv" in err and "goes with --queue" in err


# --- review of 8831e36 --------------------------------------------------------------------


def test_clock_skew_never_reorders_one_history(tmp_path: Path, repo: Repo) -> None:
    c1, _ = repo.commit({f"open/{SRS}": srs()}, minute=5)
    c2, _ = repo.commit({f"open/{SRS}": srs(ready=False)}, minute=3)  # committed "earlier"
    assert run(tmp_path, repo) == 0
    assert [(e["kind"], e["evidence"]["commit"]) for e in lines(tmp_path)] == [
        ("readiness_passed", c1),
        ("readiness_lost", c2),
    ]


def test_two_changes_of_one_uid_in_one_commit_are_stable(tmp_path: Path, repo: Repo) -> None:
    repo.commit({f"open/{SRS}": srs()})
    # The open copy loses readiness while a ready full copy appears in the restricted tree.
    c2, _ = repo.commit({f"open/{SRS}": srs(ready=False), f"restricted/{SRS}": srs()})
    for _ in range(3):
        assert run(tmp_path, repo) == 0
    assert [(e["kind"], e["evidence"]["tree"]) for e in lines(tmp_path)] == [
        ("readiness_passed", "open"),
        ("readiness_lost", "open"),
        ("readiness_passed", "restricted"),
    ]


def test_merge_is_read_on_the_first_parent_at_the_merge_commit(tmp_path: Path, repo: Repo) -> None:
    repo.commit({"open/README.md": "trees\n"})
    repo.git("checkout", "-q", "-b", "side")
    repo.commit({f"open/{SRS}": srs(ready=False)})
    repo.commit({f"open/{SRS}": srs()})
    repo.git("checkout", "-q", "main")
    repo.commit({"open/NOTES.md": "notes\n"})
    repo.minute += 1
    repo.git("merge", "-q", "--no-ff", "-m", "merge side", "side", env=repo.stamp())
    merge = repo.git("rev-parse", "HEAD").strip()
    assert run(tmp_path, repo) == 0
    assert [(e["kind"], e["at"], e["evidence"]["commit"]) for e in lines(tmp_path)] == [
        ("readiness_passed", repo.when(), merge)
    ]


def test_generated_elements_and_unknown_templates(tmp_path: Path, repo: Repo) -> None:
    elements = SRS.replace("features/FEAT-IPC-PORTS", "elements")
    repo.commit({f"open/{elements}": srs()})  # generated, never an item
    repo.commit({f"open/{SRS_B}": srs(UID_B, "SRS-IPC-0413", template="see Acme Corp")})
    repo.commit({f"open/{SRS_B}": srs(UID_B, "SRS-IPC-0413")})
    assert run(tmp_path, repo) == 0
    assert kinds(tmp_path) == []
    assert [(e["uid"], e["evidence"]["template"]) for e in lines(tmp_path)] == [
        (UID_B, "srs-ready@1")
    ]
    repo.commit({f"open/{SRS_B}": srs(UID_B, "SRS-IPC-0413", template="see Acme Corp")})
    assert run(tmp_path, repo) == 0
    assert lines(tmp_path)[-1]["evidence"]["template"] == "unknown"
    assert "acme" not in (tmp_path / "private/events.jsonl").read_text().lower()


def test_a_run_missing_a_recorded_tree_is_refused(tmp_path: Path, repo: Repo, capsys) -> None:
    repo.commit({f"restricted/{SRS}": srs()})
    assert run(tmp_path, repo) == 0
    before = (tmp_path / "private/events.jsonl").read_bytes()
    out = str(tmp_path / "private/events.jsonl")
    assert main(["events", "--out", out, "--open", str(repo.path / "open")]) == 3
    assert "restricted tree" in capsys.readouterr().err
    assert (tmp_path / "private/events.jsonl").read_bytes() == before
    # A gate-only run leaves readiness alone and is not refused.
    assert gate(tmp_path, write_queue(tmp_path, [(UID, "pending", SHA_A, SHA_B, "4")])) == 0
    assert kinds(tmp_path) == ["readiness_passed", "gate_queued"]


def test_ended_hold_with_an_older_decision_is_cleared(tmp_path: Path) -> None:
    assert gate(tmp_path, write_queue(tmp_path, [(UID, "stale", SHA_A, SHA_B, "4")])) == 0
    old = write_decisions(tmp_path, [(UID, "export", SHA_C, SHA_B, "3")])
    assert gate(tmp_path, write_queue(tmp_path, [], "empty.tsv"), old, "2026-12-21T10:00Z") == 0
    assert [(e["kind"], e["evidence"]["fields_sha256"]) for e in lines(tmp_path)] == [
        ("gate_queued", SHA_A),
        ("gate_cleared", SHA_A),
    ]


def test_file_without_a_final_newline_is_appended_on_a_new_line(tmp_path: Path) -> None:
    assert gate(tmp_path, write_queue(tmp_path, [(UID, "pending", SHA_A, SHA_B, "4")])) == 0
    path = tmp_path / "private/events.jsonl"
    path.write_bytes(path.read_bytes().rstrip(b"\n"))
    bumped = write_queue(tmp_path, [(UID, "pending", SHA_A, SHA_B, "5")], "bumped.tsv")
    assert gate(tmp_path, bumped, at="2026-12-21T10:00:00Z") == 0
    assert gate(tmp_path, bumped, at="2026-12-21T11:00:00Z") == 0
    assert kinds(tmp_path) == ["gate_queued", "gate_queued"]
