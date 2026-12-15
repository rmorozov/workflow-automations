"""Submit-time validation on the candidate tree (BS-013), on synthetic git repositories.

Every item file and coverage file is written out literally, so a failing case can be
reproduced by copying the text into two scratch repositories.
"""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from workflow_automations.backlog_sync import submit_check
from workflow_automations.backlog_sync.cli import main
from workflow_automations.backlog_sync.manifest import (
    CasConflict,
    advance,
    generation_coverage,
    read_active,
    write_generation,
)
from workflow_automations.backlog_sync.submit_check import (
    CandidateResult,
    LandError,
    StaleResult,
    check_candidate,
    init,
    land,
    read_active_pair,
    recover,
)

UID_A = "0193a5f2-7c1e-7001-9d40-000000000001"
UID_B = "0193a5f2-7c1e-7002-9d40-000000000002"
UID_C = "0193a5f2-7c1e-7003-9d40-000000000003"
UID_D = "0193a5f2-7c1e-7004-9d40-000000000004"
UID_S = "0193a5f2-7c1e-7005-9d40-000000000005"
UID_X = "0193a5f2-7c1e-7006-9d40-000000000006"
UID_Y = "0193a5f2-7c1e-7007-9d40-000000000007"

GIT_ENV = {
    **os.environ,
    "GIT_AUTHOR_NAME": "Test",
    "GIT_AUTHOR_EMAIL": "test@example.invalid",
    "GIT_COMMITTER_NAME": "Test",
    "GIT_COMMITTER_EMAIL": "test@example.invalid",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
}


def git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args], check=True, capture_output=True, env=GIT_ENV
    )
    return proc.stdout.decode().strip()


def write_files(repo: Path, files: dict[str, str | None]) -> None:
    for rel, text in files.items():
        path = repo / rel
        if text is None:
            path.unlink()
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text, encoding="utf-8")


def new_repo(path: Path, files: dict[str, str]) -> str:
    path.mkdir()
    git(path, "init", "-q", "-b", "main")
    write_files(path, {"README.md": "staging\n", **files})
    git(path, "add", "-A")
    git(path, "commit", "-q", "-m", "base")
    return git(path, "rev-parse", "HEAD")


def change(repo: Path, base: str, files: dict[str, str | None], subject: str) -> str:
    """A Gerrit-style change: one commit on ``base``, as its author made it."""
    git(repo, "checkout", "-q", "--detach", base)
    write_files(repo, files)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", subject)
    return git(repo, "rev-parse", "HEAD")


def rules(result: CandidateResult) -> list[str]:
    return [f.rule for f in result.findings]


class Queue:
    """Two staging repositories and a private state directory."""

    def __init__(self, tmp: Path, open_files: dict, restricted_files: dict, coverage: str):
        self.open = tmp / "open"
        self.restricted = tmp / "restricted"
        self.state = tmp / "state"
        self.open_base = new_repo(self.open, open_files)
        self.restricted_base = new_repo(self.restricted, restricted_files)
        cov = tmp / "coverage-1.tsv"
        cov.write_text(coverage, encoding="utf-8")
        init(self.state, self.open, "main", self.restricted, "main", cov.read_bytes())
        self.tmp = tmp

    def check(self, **kw) -> CandidateResult:
        return check_candidate(self.state, self.open, self.restricted, **kw)[0]

    def land(self, result: CandidateResult):
        return land(self.state, self.open, self.restricted, result)

    def coverage_file(self, name: str, text: str) -> Path:
        path = self.tmp / name
        path.write_text(text, encoding="utf-8")
        return path

    def active_view(self, name: str) -> Path:
        dest = self.tmp / name
        read_active_pair(self.state, self.open, self.restricted, dest)
        return dest


# --- one repository: B -> C and D -> A, then A -> B and C -> D ----------------------

FEAT_A = f"""---
uid: {UID_A}
number: FEAT-A
type: Feature
tier: open
title: Feature A
---
<!-- field: Description -->
A.
"""

FEAT_A_DEPENDS_ON_B = f"""---
uid: {UID_A}
number: FEAT-A
type: Feature
tier: open
title: Feature A
depends_on:
  - "[[FEAT-B]]"
---
<!-- field: Description -->
A.
"""

FEAT_B_DEPENDS_ON_C = f"""---
uid: {UID_B}
number: FEAT-B
type: Feature
tier: open
title: Feature B
depends_on: ["[[FEAT-C]]"]
---
<!-- field: Description -->
B.
"""

FEAT_C = f"""---
uid: {UID_C}
number: FEAT-C
type: Feature
tier: open
title: Feature C
---
<!-- field: Description -->
C.
"""

FEAT_C_DEPENDS_ON_D = f"""---
uid: {UID_C}
number: FEAT-C
type: Feature
tier: open
title: Feature C
depends_on: ["[[FEAT-D]]"]
---
<!-- field: Description -->
C.
"""

FEAT_D_DEPENDS_ON_A = f"""---
uid: {UID_D}
number: FEAT-D
type: Feature
tier: open
title: Feature D
depends_on: ["[[FEAT-A]]"]
---
<!-- field: Description -->
D.
"""

ABCD_COVERAGE = f"""record\tkey\tdisposition\tdetail
item\t{UID_A}\texported\t
item\t{UID_B}\texported\t
item\t{UID_C}\texported\t
item\t{UID_D}\texported\t
edge\tdepends_on:{UID_B}:{UID_C}\twritten\t
edge\tdepends_on:{UID_D}:{UID_A}\twritten\t
"""


@pytest.fixture
def abcd(tmp_path: Path) -> Queue:
    files = {
        "spec/features/FEAT-A/feature.md": FEAT_A,
        "spec/features/FEAT-B/feature.md": FEAT_B_DEPENDS_ON_C,
        "spec/features/FEAT-C/feature.md": FEAT_C,
        "spec/features/FEAT-D/feature.md": FEAT_D_DEPENDS_ON_A,
    }
    return Queue(tmp_path, files, {}, ABCD_COVERAGE)


@pytest.mark.parametrize("first", ["a_to_b", "c_to_d"])
def test_cycle_built_by_two_changes_fails_whichever_lands_second(abcd: Queue, first: str) -> None:
    changes = {
        "a_to_b": change(
            abcd.open,
            abcd.open_base,
            {"spec/features/FEAT-A/feature.md": FEAT_A_DEPENDS_ON_B},
            "A depends on B",
        ),
        "c_to_d": change(
            abcd.open,
            abcd.open_base,
            {"spec/features/FEAT-C/feature.md": FEAT_C_DEPENDS_ON_D},
            "C depends on D",
        ),
    }
    second = "c_to_d" if first == "a_to_b" else "a_to_b"
    alone = {name: abcd.check(open_change=sha) for name, sha in changes.items()}
    assert alone[first].findings == [] and alone[second].findings == []

    abcd.land(alone[first])
    with pytest.raises(StaleResult, match="open tip moved"):
        abcd.land(alone[second])
    again = abcd.check(open_change=changes[second])
    assert rules(again) == ["dependency-cycle"]
    assert "FEAT-A -> FEAT-B -> FEAT-C -> FEAT-D -> FEAT-A" in again.findings[0].detail


def test_landing_writes_the_derived_coverage_as_a_new_generation(abcd: Queue) -> None:
    sha = change(
        abcd.open,
        abcd.open_base,
        {"spec/features/FEAT-A/feature.md": FEAT_A_DEPENDS_ON_B},
        "A depends on B",
    )
    new = abcd.land(abcd.check(open_change=sha))
    assert (new.serial, new.generation) == (2, 2)
    assert new.restricted == abcd.restricted_base  # no restricted change: tip unchanged
    text = generation_coverage(abcd.state, 2).read_text(encoding="utf-8")
    assert text == ABCD_COVERAGE + (
        f"edge\tdepends_on:{UID_A}:{UID_B}\twritten\tadded by the candidate change\n"
    )
    # A later change on top of the landed one passes against the new generation.
    later = change(
        abcd.open,
        abcd.open_base,
        {"spec/features/FEAT-D/feature.md": FEAT_D_DEPENDS_ON_A.replace("FEAT-A]]", "FEAT-B]]")},
        "D depends on B instead of A",
    )
    result = abcd.check(open_change=later)
    assert result.findings == []
    abcd.land(result)
    text = generation_coverage(abcd.state, 3).read_text(encoding="utf-8")
    assert f"depends_on:{UID_D}:{UID_A}" not in text
    assert f"edge\tdepends_on:{UID_D}:{UID_B}\twritten\t" in text


SRS_A_0009_X = f"""---
uid: {UID_X}
number: SRS-A-0009
type: Requirement
tier: open
title: First claim on SRS-A-0009
parent: "[[FEAT-A]]"
---
<!-- field: Description -->
X.
"""

SRS_A_0009_Y = f"""---
uid: {UID_Y}
number: SRS-A-0009
type: Requirement
tier: open
title: Second claim on SRS-A-0009
parent: "[[FEAT-A]]"
---
<!-- field: Description -->
Y.
"""


def test_two_new_files_with_one_number_the_second_fails(abcd: Queue) -> None:
    x = change(
        abcd.open, abcd.open_base, {"spec/features/FEAT-A/SRS-A-0009-x.md": SRS_A_0009_X}, "x"
    )
    y = change(
        abcd.open, abcd.open_base, {"spec/features/FEAT-A/SRS-A-0009-y.md": SRS_A_0009_Y}, "y"
    )
    first, second = abcd.check(open_change=x), abcd.check(open_change=y)
    assert first.findings == [] and second.findings == []
    abcd.land(first)
    found = abcd.check(open_change=y).findings
    assert [(f.path, f.rule) for f in found] == [
        ("open/spec/features/FEAT-A/SRS-A-0009-y.md", "unique-number")
    ]


def test_a_change_that_does_not_apply_is_a_finding(abcd: Queue) -> None:
    one = change(
        abcd.open, abcd.open_base, {"spec/features/FEAT-C/feature.md": FEAT_C_DEPENDS_ON_D}, "1"
    )
    two = change(
        abcd.open,
        abcd.open_base,
        {"spec/features/FEAT-C/feature.md": FEAT_C_DEPENDS_ON_D.replace("FEAT-D]]", "FEAT-B]]")},
        "2",
    )
    abcd.land(abcd.check(open_change=one))
    result = abcd.check(open_change=two)
    assert rules(result) == ["change"]
    assert "conflicts in spec/features/FEAT-C/feature.md" in result.findings[0].detail
    with pytest.raises(LandError, match="finding"):
        abcd.land(result)


def test_a_change_must_be_one_commit_with_one_parent(abcd: Queue) -> None:
    one = change(abcd.open, abcd.open_base, {"notes.txt": "1\n"}, "1")
    two = change(abcd.open, one, {"notes.txt": "2\n"}, "2")
    merge = git(abcd.open, "commit-tree", f"{two}^{{tree}}", "-p", abcd.open_base, "-p", two)
    with pytest.raises(submit_check.GitError, match="exactly one parent"):
        abcd.check(open_change=merge)
    root = git(abcd.open, "commit-tree", f"{two}^{{tree}}")
    with pytest.raises(submit_check.GitError, match="exactly one parent"):
        abcd.check(open_change=root)


# --- staleness -----------------------------------------------------------------------


def test_result_is_stale_when_either_tip_or_the_generation_moves(abcd: Queue) -> None:
    sha = change(
        abcd.open,
        abcd.open_base,
        {"spec/features/FEAT-A/feature.md": FEAT_A_DEPENDS_ON_B},
        "A depends on B",
    )
    result = abcd.check(open_change=sha)
    active = read_active(abcd.state)
    assert result.stale_reasons(active) == []

    restricted_change = change(abcd.restricted, abcd.restricted_base, {"notes.txt": "x\n"}, "r")
    abcd.land(abcd.check(restricted_change=restricted_change))
    moved = read_active(abcd.state)
    assert result.stale_reasons(moved) == [
        f"restricted tip moved from {abcd.restricted_base[:12]} to {moved.restricted[:12]}"
    ]

    generation = write_generation(abcd.state, ABCD_COVERAGE.encode() + b"\n", moved.generation)
    newer = advance(abcd.state, moved, moved.open, moved.restricted, generation)
    fresh = abcd.check(open_change=sha)
    assert fresh.stale_reasons(newer) == []
    other = change(abcd.open, abcd.open_base, {"notes.txt": "o\n"}, "o")
    abcd.land(abcd.check(open_change=other))
    assert fresh.stale_reasons(read_active(abcd.state))[0].startswith("open tip moved")
    generation = write_generation(abcd.state, ABCD_COVERAGE.encode(), generation)
    latest = read_active(abcd.state)
    advance(abcd.state, latest, latest.open, latest.restricted, generation)
    assert abcd.check(open_change=sha).stale_reasons(read_active(abcd.state)) == []
    assert result.stale_reasons(read_active(abcd.state)) == [
        f"open tip moved from {abcd.open_base[:12]} to {latest.open[:12]}",
        f"restricted tip moved from {abcd.restricted_base[:12]} to {latest.restricted[:12]}",
        f"generation moved from 1 to {generation}",
    ]
    with pytest.raises(StaleResult):
        abcd.land(result)


def test_explicit_old_tips_are_reported_stale(abcd: Queue) -> None:
    other = change(abcd.open, abcd.open_base, {"notes.txt": "o\n"}, "o")
    abcd.land(abcd.check(open_change=other))
    sha = change(abcd.open, abcd.open_base, {"notes.txt": "p\n"}, "p")
    result = abcd.check(open_change=sha, open_tip=abcd.open_base, generation=1)
    assert rules(result) == ["stale"]
    assert result.findings[0].path == "manifest"
    assert "open tip moved" in result.findings[0].detail


def test_a_lost_compare_and_swap_drops_what_the_loser_wrote(abcd: Queue, monkeypatch) -> None:
    sha = change(
        abcd.open,
        abcd.open_base,
        {"spec/features/FEAT-A/feature.md": FEAT_A_DEPENDS_ON_B},
        "A depends on B",
    )
    result = abcd.check(open_change=sha)
    real_advance = submit_check.advance

    def racing_advance(state, expected, open_rev, restricted_rev, generation):
        # Another queue member promotes serial 2 between our writes and our swap.
        real_advance(state, expected, expected.open, expected.restricted, expected.generation)
        return real_advance(state, expected, open_rev, restricted_rev, generation)

    monkeypatch.setattr(submit_check, "advance", racing_advance)
    with pytest.raises(StaleResult, match="serial"):
        abcd.land(result)
    assert read_active(abcd.state).serial == 2
    assert recover(abcd.state, abcd.open, abcd.restricted) == []  # nothing left behind


def test_advance_is_a_compare_and_swap(abcd: Queue) -> None:
    first = read_active(abcd.state)
    advance(abcd.state, first, first.open, first.restricted, first.generation)
    with pytest.raises(CasConflict):
        advance(abcd.state, first, first.open, first.restricted, first.generation)
    assert read_active(abcd.state).serial == 2


# --- across repositories ---------------------------------------------------------------

FEAT_A_REQUIRED_BY_C = f"""---
uid: {UID_A}
number: FEAT-A
type: Feature
tier: open
title: Feature A
required_by: ["[[FEAT-C]]"]
---
<!-- field: Description -->
A.
"""

FEAT_A_REQUIRED_BY_C_DEPENDS_ON_B = f"""---
uid: {UID_A}
number: FEAT-A
type: Feature
tier: open
title: Feature A
depends_on: ["[[FEAT-B]]"]
required_by: ["[[FEAT-C]]"]
---
<!-- field: Description -->
A.
"""

MIRROR_B = f"""---
uid: {UID_B}
number: FEAT-B
type: Feature
stub: mirror
tier: restricted
---
"""

MIRROR_C = f"""---
uid: {UID_C}
number: FEAT-C
type: Feature
stub: mirror
tier: restricted
---
"""

RESTRICTED_B = f"""---
uid: {UID_B}
number: FEAT-B
type: Feature
tier: restricted
title: Restricted feature B
---
<!-- field: Description -->
B.
"""

RESTRICTED_B_DEPENDS_ON_C = f"""---
uid: {UID_B}
number: FEAT-B
type: Feature
tier: restricted
title: Restricted feature B
depends_on: ["[[FEAT-C]]"]
---
<!-- field: Description -->
B.
"""

RESTRICTED_C = f"""---
uid: {UID_C}
number: FEAT-C
type: Feature
tier: restricted
title: Restricted feature C
---
<!-- field: Description -->
C.
"""

CROSS_COVERAGE = f"""record\tkey\tdisposition\tdetail
item\t{UID_A}\texported\t
item\t{UID_B}\tmirror\t
item\t{UID_C}\tmirror\t
edge\tdepends_on:{UID_C}:{UID_A}\twritten\tstored on A as required_by
"""


@pytest.mark.parametrize("first", ["open", "restricted"])
def test_cross_repository_cycle_fails_whichever_lands_second(tmp_path: Path, first: str) -> None:
    queue = Queue(
        tmp_path,
        {
            "spec/features/FEAT-A/feature.md": FEAT_A_REQUIRED_BY_C,
            f"spec/stubs/{UID_B}.md": MIRROR_B,
            f"spec/stubs/{UID_C}.md": MIRROR_C,
        },
        {
            "spec/features/FEAT-B/feature.md": RESTRICTED_B,
            "spec/features/FEAT-C/feature.md": RESTRICTED_C,
        },
        CROSS_COVERAGE,
    )
    open_change = change(
        queue.open,
        queue.open_base,
        {"spec/features/FEAT-A/feature.md": FEAT_A_REQUIRED_BY_C_DEPENDS_ON_B},
        "A depends on restricted B",
    )
    restricted_change = change(
        queue.restricted,
        queue.restricted_base,
        {"spec/features/FEAT-B/feature.md": RESTRICTED_B_DEPENDS_ON_C},
        "B depends on C",
    )
    kwargs = {
        "open": {"open_change": open_change},
        "restricted": {"restricted_change": restricted_change},
    }
    second = "restricted" if first == "open" else "open"
    alone = {name: queue.check(**kw) for name, kw in kwargs.items()}
    assert alone["open"].findings == [] and alone["restricted"].findings == []
    queue.land(alone[first])
    with pytest.raises(StaleResult):
        queue.land(alone[second])
    again = queue.check(**kwargs[second])
    assert rules(again) == ["dependency-cycle"]
    assert "FEAT-A -> FEAT-B -> FEAT-C -> FEAT-A" in again.findings[0].detail


# --- paired transitions ----------------------------------------------------------------

FEAT_B_OPEN = f"""---
uid: {UID_B}
number: FEAT-B
type: Feature
tier: open
title: Feature B
---
<!-- field: Description -->
B.
"""

SRS_B_0001 = f"""---
uid: {UID_S}
number: SRS-B-0001
type: Requirement
tier: open
title: Needs feature A
parent: "[[FEAT-B]]"
depends_on: ["[[FEAT-A]]"]
---
<!-- field: Description -->
S.
"""

MIRROR_A = f"""---
uid: {UID_A}
number: FEAT-A
type: Feature
stub: mirror
tier: restricted
---
"""

RESTRICTED_A = f"""---
uid: {UID_A}
number: FEAT-A
type: Feature
tier: restricted
title: Feature A
---
<!-- field: Description -->
A.
"""

OPEN_COVERAGE = f"""record\tkey\tdisposition\tdetail
item\t{UID_A}\texported\t
item\t{UID_B}\texported\t
item\t{UID_S}\texported\t
edge\tparent:{UID_S}:{UID_B}\twritten\t
edge\tdepends_on:{UID_S}:{UID_A}\twritten\t
"""

RESTRICTED_A_COVERAGE = OPEN_COVERAGE.replace(f"{UID_A}\texported", f"{UID_A}\tmirror")

A_PATH = "spec/features/FEAT-A/feature.md"
A_STUB = f"spec/stubs/{UID_A}.md"


@pytest.fixture
def pair(tmp_path: Path) -> Queue:
    files = {
        A_PATH: FEAT_A,
        "spec/features/FEAT-B/feature.md": FEAT_B_OPEN,
        "spec/features/FEAT-B/SRS-B-0001.md": SRS_B_0001,
    }
    return Queue(tmp_path, files, {}, OPEN_COVERAGE)


def to_restricted(q: Queue) -> tuple[str, str, Path]:
    base = read_active(q.state)
    open_change = change(q.open, base.open, {A_PATH: None, A_STUB: MIRROR_A}, "A becomes a mirror")
    restricted_change = change(q.restricted, base.restricted, {A_PATH: RESTRICTED_A}, "A arrives")
    return (
        open_change,
        restricted_change,
        q.coverage_file("to-restricted.tsv", RESTRICTED_A_COVERAGE),
    )


def to_open(q: Queue) -> tuple[str, str, Path]:
    base = read_active(q.state)
    open_change = change(q.open, base.open, {A_STUB: None, A_PATH: FEAT_A}, "A is open again")
    restricted_change = change(q.restricted, base.restricted, {A_PATH: None}, "A leaves")
    return open_change, restricted_change, q.coverage_file("to-open.tsv", OPEN_COVERAGE)


def uid_and_tier_of_a(view: Path) -> list[tuple[str, str, str]]:
    found = []
    for tree in ("open", "restricted"):
        for path in sorted((view / tree).rglob("*.md")):
            text = path.read_text(encoding="utf-8")
            if "number: FEAT-A\n" in text:
                tier = text.split("tier: ", 1)[1].split("\n", 1)[0]
                uid = text.split("uid: ", 1)[1].split("\n", 1)[0]
                found.append((tree, uid, tier))
    return found


def test_reclassification_lands_only_as_one_paired_candidate(pair: Queue) -> None:
    for direction, expected in (
        (to_restricted, [("open", UID_A, "restricted"), ("restricted", UID_A, "restricted")]),
        (to_open, [("open", UID_A, "open")]),
    ):
        open_change, restricted_change, coverage = direction(pair)
        for single in (
            {"open_change": open_change},
            {"open_change": open_change, "coverage": coverage},
            {"restricted_change": restricted_change},
            {"restricted_change": restricted_change, "coverage": coverage},
        ):
            assert pair.check(**single).findings != [], (direction.__name__, single)
        paired = pair.check(
            open_change=open_change, restricted_change=restricted_change, coverage=coverage
        )
        assert paired.findings == [], direction.__name__
        pair.land(paired)
        assert uid_and_tier_of_a(pair.active_view(f"view-{direction.__name__}")) == expected
    assert read_active(pair.state).serial == 3


def test_single_repository_orders_name_the_half_transition(pair: Queue) -> None:
    open_change, restricted_change, coverage = to_restricted(pair)
    open_only = pair.check(open_change=open_change, coverage=coverage)
    assert ("open/" + A_STUB, "mirror") in [(f.path, f.rule) for f in open_only.findings]
    restricted_only = pair.check(restricted_change=restricted_change, coverage=coverage)
    assert ("restricted/" + A_PATH, "unique-uid") in [
        (f.path, f.rule) for f in restricted_only.findings
    ]


def test_crash_between_the_two_writes_leaves_the_old_manifest_in_force(
    pair: Queue, monkeypatch
) -> None:
    open_change, restricted_change, coverage = to_restricted(pair)
    paired = pair.check(
        open_change=open_change, restricted_change=restricted_change, coverage=coverage
    )
    before = read_active(pair.state)
    real_write = submit_check._write_revision
    calls: list[Path] = []

    class Crash(Exception):
        pass

    def write_then_crash(repo, tree, parent, message):
        calls.append(repo)
        if len(calls) == 2:
            raise Crash("power lost before the restricted revision was written")
        return real_write(repo, tree, parent, message)

    monkeypatch.setattr(submit_check, "_write_revision", write_then_crash)
    with pytest.raises(Crash):
        pair.land(paired)
    monkeypatch.setattr(submit_check, "_write_revision", real_write)

    assert read_active(pair.state) == before
    view = pair.active_view("after-crash")
    assert uid_and_tier_of_a(view) == [("open", UID_A, "open")]
    assert (view / "coverage.tsv").read_text(encoding="utf-8") == OPEN_COVERAGE
    assert not (view / "open" / A_STUB).exists()

    actions = recover(pair.state, pair.open, pair.restricted)
    assert len(actions) == 2
    assert actions[0].startswith("open: discarded unnamed revision ")
    assert actions[1] == "discarded unnamed generation 2"
    assert recover(pair.state, pair.open, pair.restricted) == []

    pair.land(paired)
    after = read_active(pair.state)
    assert after.serial == before.serial + 1
    assert uid_and_tier_of_a(pair.active_view("after-retry")) == [
        ("open", UID_A, "restricted"),
        ("restricted", UID_A, "restricted"),
    ]


def test_land_refuses_a_result_whose_coverage_file_changed(pair: Queue) -> None:
    open_change, restricted_change, coverage = to_restricted(pair)
    paired = pair.check(
        open_change=open_change, restricted_change=restricted_change, coverage=coverage
    )
    coverage.write_text(OPEN_COVERAGE, encoding="utf-8")
    with pytest.raises(LandError, match="no longer reproduces"):
        pair.land(paired)
    assert read_active(pair.state).serial == 1


# --- command line ----------------------------------------------------------------------


def test_cli_check_land_and_show(abcd: Queue, capsys) -> None:
    sha = change(
        abcd.open,
        abcd.open_base,
        {"spec/features/FEAT-A/feature.md": FEAT_A_DEPENDS_ON_B},
        "A depends on B",
    )
    repos = ["--state", str(abcd.state), "--open-repo", str(abcd.open)]
    repos += ["--restricted-repo", str(abcd.restricted)]
    result = abcd.tmp / "result.json"
    argv = ["check", "--candidate", *repos, "--open-change", sha, "--result", str(result)]
    argv += ["--open-tip", abcd.open_base, "--restricted-tip", "main", "--generation", "1"]
    assert main(argv) == 0
    data = json.loads(result.read_text(encoding="utf-8"))
    assert data["base"] == {
        "serial": 1,
        "open": abcd.open_base,
        "restricted": abcd.restricted_base,
        "generation": 1,
    }
    assert data["changes"]["open"] == sha and data["clean"] is True
    assert main(["land", *repos, "--result", str(result)]) == 0
    capsys.readouterr()
    assert main(["manifest", "show", "--state", str(abcd.state)]) == 0
    shown = json.loads(capsys.readouterr().out)
    assert (shown["serial"], shown["generation"]) == (2, 2)
    assert main(["land", *repos, "--result", str(result)]) == 1
    assert capsys.readouterr().out.startswith("manifest: stale: open tip moved from ")
    assert main(["manifest", "recover", *repos]) == 0


def test_cli_init_and_findings(tmp_path: Path, capsys) -> None:
    open_repo, restricted_repo = tmp_path / "o", tmp_path / "r"
    new_repo(open_repo, {"spec/features/FEAT-A/feature.md": FEAT_A})
    new_repo(restricted_repo, {})
    coverage = tmp_path / "c.tsv"
    coverage.write_text(f"record\tkey\tdisposition\tdetail\nitem\t{UID_A}\texported\t\n")
    state = tmp_path / "state"
    repos = ["--state", str(state), "--open-repo", str(open_repo)]
    repos += ["--restricted-repo", str(restricted_repo)]
    init_argv = ["manifest", "init", *repos, "--open-rev", "main", "--restricted-rev", "main"]
    assert main([*init_argv, "--coverage", str(coverage)]) == 0
    capsys.readouterr()
    sha = change(open_repo, "main", {"spec/features/FEAT-A/feature.md": FEAT_A_DEPENDS_ON_B}, "x")
    assert main(["check", "--candidate", *repos, "--open-change", sha]) == 1
    out = capsys.readouterr().out
    assert "open/spec/features/FEAT-A/feature.md: open-link: `depends_on: [[FEAT-B]]`" in out
    with pytest.raises(SystemExit) as exc:
        main([*init_argv, "--coverage", str(coverage)])
    assert exc.value.code == 2


@pytest.mark.parametrize(
    "argv",
    [
        ["check", "--open", ".", "--open-change", "HEAD"],
        ["check", "--combined", ".", ".", "--coverage", "c", "--state", "s"],
        ["check", "--candidate", "--open-change", "HEAD"],
        ["check", "--candidate", "--state", "s", "--open-repo", "o", "--restricted-repo", "r"],
    ],
)
def test_cli_usage_errors(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as exc:
        main(argv)
    assert exc.value.code == 2


# --- owner's review of 3369368 ---------------------------------------------------------

FEAT_A_NEW_UID = FEAT_A.replace(UID_A, UID_X)

FEAT_A_AS_B = f"""---
uid: {UID_A}
number: FEAT-B
type: Feature
tier: open
title: Feature A
---
<!-- field: Description -->
A.
"""

FEAT_B_AS_A = f"""---
uid: {UID_B}
number: FEAT-A
type: Feature
tier: open
title: Feature B
---
<!-- field: Description -->
B.
"""

SRS_B_0001_MOVED_UNDER_A = SRS_B_0001.replace('parent: "[[FEAT-B]]"', 'parent: "[[FEAT-A]]"')

NEW_Y = f"NEW-{UID_Y}"

SRS_PROVISIONAL = f"""---
uid: {UID_Y}
number: {NEW_Y}
type: Requirement
tier: open
title: Born in the repository
parent: "[[FEAT-B]]"
---
<!-- field: Description -->
Y.
"""

SRS_B_0002 = SRS_PROVISIONAL.replace(f"number: {NEW_Y}", "number: SRS-B-0002")


def identity_details(result: CandidateResult) -> list[str]:
    return [f.detail for f in result.findings if f.rule == "identity"]


def test_uid_replacement_is_refused_with_or_without_coverage(pair: Queue) -> None:
    sha = change(pair.open, pair.open_base, {A_PATH: FEAT_A_NEW_UID}, "FEAT-A gets a new uid")
    derived = pair.check(open_change=sha)
    assert identity_details(derived) == [
        f"number FEAT-A is bound to uid {UID_A}; the candidate gives it uid {UID_X}"
    ]
    coverage = pair.coverage_file("replaced.tsv", OPEN_COVERAGE.replace(UID_A, UID_X))
    explicit = pair.check(open_change=sha, coverage=coverage)
    assert identity_details(explicit) == identity_details(derived)
    for result in (derived, explicit):
        with pytest.raises(LandError):
            pair.land(result)
    assert read_active(pair.state).serial == 1


def test_swapping_two_numbers_is_refused(pair: Queue) -> None:
    sha = change(
        pair.open,
        pair.open_base,
        {A_PATH: FEAT_B_AS_A, "spec/features/FEAT-B/feature.md": FEAT_A_AS_B},
        "swap FEAT-A and FEAT-B",
    )
    result = pair.check(open_change=sha)
    assert sorted(identity_details(result)) == sorted(
        [
            f"number FEAT-A is bound to uid {UID_A}; the candidate gives it uid {UID_B}",
            f"uid {UID_B} is number FEAT-B; the candidate renumbers it FEAT-A",
            f"number FEAT-B is bound to uid {UID_B}; the candidate gives it uid {UID_A}",
            f"uid {UID_A} is number FEAT-A; the candidate renumbers it FEAT-B",
        ]
    )


def test_a_move_that_keeps_identity_lands(pair: Queue) -> None:
    sha = change(
        pair.open,
        pair.open_base,
        {
            "spec/features/FEAT-B/SRS-B-0001.md": None,
            "spec/features/FEAT-A/SRS-B-0001.md": SRS_B_0001_MOVED_UNDER_A,
        },
        "SRS-B-0001 moves under FEAT-A",
    )
    result = pair.check(open_change=sha)
    assert result.findings == []
    pair.land(result)
    text = generation_coverage(pair.state, 2).read_text(encoding="utf-8")
    assert f"parent:{UID_S}:{UID_B}" not in text
    assert f"edge\tparent:{UID_S}:{UID_A}\twritten\t" in text


def test_a_provisional_number_may_become_a_readable_one_but_not_change_again(
    pair: Queue,
) -> None:
    born = change(
        pair.open, pair.open_base, {f"spec/features/FEAT-B/{NEW_Y}.md": SRS_PROVISIONAL}, "new"
    )
    pair.land(pair.check(open_change=born))
    numbered = change(
        pair.open,
        read_active(pair.state).open,
        {
            f"spec/features/FEAT-B/{NEW_Y}.md": None,
            "spec/features/FEAT-B/SRS-B-0002.md": SRS_B_0002,
        },
        "bot assigns SRS-B-0002",
    )
    result = pair.check(open_change=numbered)
    assert result.findings == []
    pair.land(result)
    renumber = change(
        pair.open,
        read_active(pair.state).open,
        {
            "spec/features/FEAT-B/SRS-B-0002.md": None,
            "spec/features/FEAT-B/SRS-B-0003.md": SRS_B_0002.replace("SRS-B-0002", "SRS-B-0003"),
        },
        "SRS-B-0002 becomes SRS-B-0003",
    )
    assert identity_details(pair.check(open_change=renumber)) == [
        f"uid {UID_Y} is number SRS-B-0002; the candidate renumbers it SRS-B-0003"
    ]


def files_under(view: Path) -> list[str]:
    return sorted(p.relative_to(view).as_posix() for p in view.rglob("*") if p.is_file())


def test_reusing_a_consumer_destination_never_keeps_removed_files(pair: Queue) -> None:
    dest = pair.tmp / "consumer"
    pair.active_view("consumer")
    before = files_under(dest)
    assert "open/" + A_PATH in before
    for step, direction in enumerate((to_restricted, to_open)):
        open_change, restricted_change, coverage = direction(pair)
        pair.land(
            pair.check(
                open_change=open_change, restricted_change=restricted_change, coverage=coverage
            )
        )
        read_active_pair(pair.state, pair.open, pair.restricted, dest)
        assert files_under(dest) == files_under(pair.active_view(f"fresh-{step}"))
        assert dest.is_symlink()
    assert files_under(dest) == before
    # Only the current snapshot is left beside the link.
    assert sorted(p.name for p in pair.tmp.iterdir() if p.name.startswith(".consumer.")) == [
        ".consumer.lock",
        ".consumer.refresh",
        os.readlink(dest),
    ]


def test_a_consumer_destination_with_foreign_content_is_refused(pair: Queue) -> None:
    dest = pair.tmp / "busy"
    (dest / "open" / "spec").mkdir(parents=True)
    (dest / "open" / "spec" / "stale.md").write_text("old\n", encoding="utf-8")
    with pytest.raises(submit_check.ManifestError, match="not a snapshot link"):
        read_active_pair(pair.state, pair.open, pair.restricted, dest)
    with pytest.raises(submit_check.GitError, match="not empty"):
        submit_check.materialize(pair.open, "HEAD^{tree}", dest / "open")


# --- owner's re-review of 47cbe55 -------------------------------------------------------


def test_a_retired_number_keeps_its_uid_across_lands(pair: Queue) -> None:
    deleted = change(
        pair.open,
        pair.open_base,
        {A_PATH: None, "spec/features/FEAT-B/SRS-B-0001.md": None},
        "delete FEAT-A and SRS-B-0001",
    )
    result = pair.check(open_change=deleted)
    assert result.findings == []
    pair.land(result)
    bindings = (pair.state / "generations" / "2" / "bindings.tsv").read_text(encoding="utf-8")
    assert f"FEAT-A\t{UID_A}\n" in bindings and f"SRS-B-0001\t{UID_S}\n" in bindings

    tip = read_active(pair.state).open
    impostor = change(pair.open, tip, {A_PATH: FEAT_A_NEW_UID}, "recreate FEAT-A, new uid")
    refused = pair.check(open_change=impostor)
    assert identity_details(refused) == [
        f"number FEAT-A is bound to uid {UID_A}; the candidate gives it uid {UID_X}"
    ]
    with pytest.raises(LandError):
        pair.land(refused)

    restored = change(pair.open, tip, {A_PATH: FEAT_A}, "restore FEAT-A with its uid")
    result = pair.check(open_change=restored)
    assert result.findings == []
    pair.land(result)
    assert read_active(pair.state).serial == 3
    # The impostor's uid never got a binding, so it can still take a fresh number.
    assert f"\t{UID_X}\n" not in (pair.state / "generations" / "3" / "bindings.tsv").read_text(
        encoding="utf-8"
    )


def test_an_older_reader_never_republishes_withdrawn_content(pair: Queue, monkeypatch) -> None:
    import threading

    dest = pair.tmp / "shared"
    real_materialize = submit_check.materialize
    paused, release = threading.Event(), threading.Event()

    def slow_materialize(repo, tree, target):
        if threading.current_thread().name == "old" and not paused.is_set():
            paused.set()
            assert release.wait(10)
        return real_materialize(repo, tree, target)

    monkeypatch.setattr(submit_check, "materialize", slow_materialize)
    served: dict[str, int] = {}

    def reader(name: str) -> None:
        served[name] = read_active_pair(pair.state, pair.open, pair.restricted, dest).serial

    old_reader = threading.Thread(target=reader, args=("old",), name="old")
    old_reader.start()
    assert paused.wait(10)  # the serial-1 read is inside materialize, holding the lock
    open_change, restricted_change, coverage = to_restricted(pair)
    pair.land(
        pair.check(open_change=open_change, restricted_change=restricted_change, coverage=coverage)
    )
    new_reader = threading.Thread(target=reader, args=("new",), name="new")
    new_reader.start()
    new_reader.join(0.5)
    assert new_reader.is_alive()  # it waits for the older refresh instead of racing it
    release.set()
    old_reader.join(10)
    new_reader.join(10)
    assert served == {"old": 1, "new": 2}
    assert uid_and_tier_of_a(dest) == [
        ("open", UID_A, "restricted"),
        ("restricted", UID_A, "restricted"),
    ]
    assert not (dest / "open" / A_PATH).exists()


# --- owner's re-review of 7a6a95d -------------------------------------------------------


def test_a_missing_bindings_file_fails_closed_until_rebuilt(pair: Queue) -> None:
    deleted = change(
        pair.open,
        pair.open_base,
        {A_PATH: None, "spec/features/FEAT-B/SRS-B-0001.md": None},
        "delete FEAT-A and SRS-B-0001",
    )
    pair.land(pair.check(open_change=deleted))
    active = read_active(pair.state)
    (pair.state / "generations" / str(active.generation) / "bindings.tsv").unlink()
    impostor = change(pair.open, active.open, {A_PATH: FEAT_A_NEW_UID}, "recreate, new uid")
    with pytest.raises(submit_check.ManifestError, match="rebuild-bindings"):
        pair.check(open_change=impostor)
    repos = ["--state", str(pair.state), "--open-repo", str(pair.open)]
    repos += ["--restricted-repo", str(pair.restricted)]
    with pytest.raises(SystemExit) as exc:
        main(["check", "--candidate", *repos, "--open-change", impostor])
    assert exc.value.code == 2

    assert main(["manifest", "rebuild-bindings", *repos]) == 0
    rebuilt = read_active(pair.state)
    assert rebuilt.serial == active.serial + 1
    assert (rebuilt.open, rebuilt.restricted) == (active.open, active.restricted)
    text = (pair.state / "generations" / str(rebuilt.generation) / "bindings.tsv").read_text(
        encoding="utf-8"
    )
    assert f"FEAT-A\t{UID_A}\n" in text  # recovered from the serial-1 pair
    assert identity_details(pair.check(open_change=impostor)) == [
        f"number FEAT-A is bound to uid {UID_A}; the candidate gives it uid {UID_X}"
    ]
    restored = change(pair.open, active.open, {A_PATH: FEAT_A}, "restore FEAT-A")
    assert pair.check(open_change=restored).findings == []


def test_a_pinned_view_keeps_one_generation_across_a_refresh(pair: Queue) -> None:
    import threading

    dest = pair.tmp / "pinned"
    read_active_pair(pair.state, pair.open, pair.restricted, dest)
    refresher: threading.Thread | None = None
    with submit_check.pinned_view(dest) as view:
        assert view.serial == 1
        assert "tier: open" in (view.open / A_PATH).read_text(encoding="utf-8")
        open_change, restricted_change, coverage = to_restricted(pair)
        pair.land(
            pair.check(
                open_change=open_change, restricted_change=restricted_change, coverage=coverage
            )
        )
        refresher = threading.Thread(
            target=read_active_pair, args=(pair.state, pair.open, pair.restricted, dest)
        )
        refresher.start()
        refresher.join(0.5)
        assert refresher.is_alive()  # the switch waits for this reader
        # The rest of the read still sees serial 1: no restricted FEAT-A, old coverage.
        assert not (view.restricted / A_PATH).exists()
        assert view.coverage.read_text(encoding="utf-8") == OPEN_COVERAGE
        assert (view.open / A_PATH).exists()
    refresher.join(10)
    assert not refresher.is_alive()
    with submit_check.pinned_view(dest) as view:
        assert view.serial == 2
        assert (view.restricted / A_PATH).exists() and not (view.open / A_PATH).exists()
        assert view.coverage.read_text(encoding="utf-8") == RESTRICTED_A_COVERAGE
