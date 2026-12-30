"""Verify and release tail stages L6 and L7 per release line (CT-023).

Hand-derived scenarios on top of test_srs's ``complete`` SRS, whose L5 ends at hour 100.
Times are hours after test_srs.BASE; each expectation is checked by hand against
docs/specs/value-stream.md#stages. The containment table is written with
``containment.table_tsv``, the writer ``cycle-time contain --table`` uses.
"""

from __future__ import annotations

import csv
import io
from pathlib import Path

import pytest
from test_srs import H, World, complete, t, task, us

from workflow_automations.cycle_time import containment, execution_view, model, release_tail, srs
from workflow_automations.cycle_time import events as stage_events
from workflow_automations.cycle_time.cli import main

TRUNK = "master"


class Release(World):
    """A World with merged changes on its Tasks, Bugs and a containment table."""

    def __init__(self, tmp: Path, as_of: float = 1000) -> None:
        super().__init__(tmp, as_of)
        self.rows: list[dict[str, str]] = []

    def change(
        self, wi_id: int, number: int, merged_at: float = 95, branch=TRUNK, merged=True, **extra
    ):
        """Give the Task's topic a change; ``merged=False`` abandons it."""
        topic = next(x for x in self.topics if x["id"] == f"topic-{wi_id}")
        end = {"at": t(merged_at), "kind": "merged" if merged else "abandoned"}
        if merged:
            end["commit"] = f"{number:040x}"
        topic["changes"].append(
            {
                "number": number,
                "repo": "platform/os",
                "branch": branch,
                "events": [{"at": t(merged_at - 5), "kind": "patchset", "patchset": 1}, end],
                **extra,
            }
        )

    def tag(self, number: int, line: str, at: float, branch=TRUNK) -> None:
        self.row(number, branch, line=line, status="tagged", tag=f"{line}.0", tag_at=t(at))

    def row(self, number: int, branch=TRUNK, **values: str) -> None:
        row = dict.fromkeys(containment.TABLE_COLUMNS, "")
        row.update(change=str(number), repo="platform/os", branch=branch, **values)
        self.rows.append(row)

    def bug(self, wi_id: int, opened: float, *states: tuple[str, float], srs_id: int = 200):
        raw = task(wi_id, opened, *states)
        raw["type"] = "Bug"
        self.work.append(raw)
        self.view_items.append((f"bug-{wi_id}", wi_id, "Bug", ",".join([uid_of(srs_id)])))

    def write_all(self) -> dict[str, Path]:
        paths = self.write()
        table = self.tmp / "containment.tsv"
        table.write_text(containment.table_tsv(self.rows), encoding="utf-8")
        return {**paths, "table": table}

    def compute(self) -> srs.Computed:
        paths = self.write_all()
        return srs.compute_stages(
            model.read(paths["input"]),
            execution_view.read(paths["view"]),
            stage_events.read(paths["events"]),
            srs.read_config(paths["config"]),
            table=release_tail.read_table(paths["table"]),
        )


def uid_of(srs_id: int) -> str:
    return f"0190f000-0000-7000-8000-{srs_id:012d}"


def shipped(tmp: Path, as_of: float = 1000) -> Release:
    """complete(): L5 ends at 100; Task 301 merged change 1 on trunk at 95."""
    tmp.mkdir(exist_ok=True)
    world = Release(tmp, as_of)
    complete(world)
    world.change(301, 1)
    return world


def tails(result: srs.SrsStages) -> dict[tuple[str, str], tuple[str, float | None, tuple]]:
    """(line, stage) -> (status, hours, flags)."""
    return {
        (s.line, s.stage): (s.status, None if s.duration is None else s.duration / H, s.flags)
        for s in result.tails
    }


def assert_adds_up(result: srs.SrsStages, line: str, end_hours: float) -> None:
    """L0 to L5 and the line's L6 and L7 cut [start, end] with no gap and no overlap."""
    stages = [s for s in result.line_stages(line) if s.start is not None and s.end is not None]
    assert sum(s.duration for s in stages) == us(end_hours) - result.start
    cursor = result.start
    for s in stages:
        assert s.start == cursor
        cursor = s.end


def only(world: Release) -> srs.SrsStages:
    [result] = world.compute().srs
    return result


def test_no_bugs_gives_zero_length_l6_without_flag(tmp_path: Path) -> None:
    world = shipped(tmp_path)
    world.tag(1, "R1", 150)
    result = only(world)
    assert tails(result) == {
        ("R1", "L6"): ("done", 0, ()),
        ("R1", "L7"): ("done", 50, ()),
    }
    assert_adds_up(result, "R1", 150)


def test_bug_open_at_the_tag_ends_l6_and_l7_at_the_tag(tmp_path: Path) -> None:
    world = shipped(tmp_path)
    world.tag(1, "R1", 150)
    world.bug(500, 110, ("Active", 111), ("Closed", 170))  # opened before, closed after
    world.bug(501, 160)  # opened after the tag: not this line's
    result = only(world)
    assert tails(result) == {
        ("R1", "L6"): ("done", 50, ("open_at_release",)),
        ("R1", "L7"): ("done", 0, ()),  # at the tag, not later
    }
    assert_adds_up(result, "R1", 150)


def test_last_bug_closed_before_the_tag_ends_l6(tmp_path: Path) -> None:
    world = shipped(tmp_path)
    world.tag(1, "R1", 150)
    world.bug(500, 90, ("Closed", 95))  # closed before L5 ended: no time of its own
    world.bug(501, 105, ("Active", 106), ("Closed", 120))
    result = only(world)
    assert tails(result) == {
        ("R1", "L6"): ("done", 20, ()),
        ("R1", "L7"): ("done", 30, ()),
    }
    assert_adds_up(result, "R1", 150)


def test_reopened_bug_counts_its_last_close_before_the_tag(tmp_path: Path) -> None:
    world = shipped(tmp_path)
    world.tag(1, "R1", 150)
    # Closed 120, reopened 125, closed again 140, reopened after the tag at 160.
    world.bug(500, 105, ("Closed", 120), ("Active", 125), ("Closed", 140), ("Active", 160))
    result = only(world)
    assert tails(result)[("R1", "L6")] == ("done", 40, ())
    assert_adds_up(result, "R1", 150)


def test_trunk_release_and_cherry_pick_give_two_pairs_over_one_l0_to_l5(tmp_path: Path) -> None:
    world = shipped(tmp_path)
    world.change(301, 2, merged_at=98, branch="release/1")  # the cherry-pick to R1
    world.tag(1, "R2", 300)
    world.tag(2, "R1", 200, branch="release/1")
    world.bug(500, 105, ("Closed", 130))
    result = only(world)
    assert result.lines == ["R1", "R2"]  # by tag time
    assert tails(result) == {
        ("R1", "L6"): ("done", 30, ()),
        ("R1", "L7"): ("done", 70, ()),
        ("R2", "L6"): ("done", 30, ()),
        ("R2", "L7"): ("done", 170, ()),
    }
    assert [s.stage for s in result.stages] == list(srs.STAGES)  # shared, written once
    assert_adds_up(result, "R1", 200)
    assert_adds_up(result, "R2", 300)


def test_two_changes_on_one_line_wait_for_the_tag_with_both(tmp_path: Path) -> None:
    world = shipped(tmp_path)
    world.add_task(task(302, 62, ("Active", 70), ("Closed", 90)), (200,))
    world.change(302, 3, merged_at=88)
    world.tag(1, "R1", 180)
    world.row(3, line="R1", status="tagged", tag="R1.0-rc", tag_at=t(150))
    result = only(world)
    assert tails(result)[("R1", "L7")] == ("done", 80, ())  # 100 -> 180, not 150
    assert_adds_up(result, "R1", 180)


def test_trunk_changes_that_reach_different_majors_give_a_pair_each(tmp_path: Path) -> None:
    world = shipped(tmp_path)
    world.change(301, 4, merged_at=99)
    world.tag(1, "R1", 150)
    world.tag(4, "R2", 400)  # merged after R1 branched
    result = only(world)
    assert tails(result) == {
        ("R1", "L6"): ("done", 0, ()),
        ("R1", "L7"): ("done", 50, ()),
        ("R2", "L6"): ("done", 0, ()),
        ("R2", "L7"): ("done", 300, ()),
    }
    assert_adds_up(result, "R2", 400)


def test_all_tasks_closed_and_no_tag_yet_stays_open(tmp_path: Path) -> None:
    world = shipped(tmp_path, as_of=500)
    world.row(1, status="untagged")  # trunk: the next major will ship it
    world.bug(500, 105, ("Closed", 130))
    result = only(world)
    assert tails(result) == {
        ("", "L6"): ("done", 30, ()),
        ("", "L7"): ("open", 370, ("open",)),
    }
    assert_adds_up(result, "", 500)


def test_bug_still_open_and_no_tag_keeps_l6_open(tmp_path: Path) -> None:
    world = shipped(tmp_path, as_of=500)
    world.row(1, status="untagged")
    world.bug(500, 105, ("Active", 110))
    result = only(world)
    assert tails(result) == {("", "L6"): ("open", 400, ("open",))}  # no L7 yet
    assert_adds_up(result, "", 500)


def test_tasks_that_merged_no_code_have_no_l7(tmp_path: Path) -> None:
    world = Release(tmp_path)
    complete(world)
    world.change(301, 5, merged=False)  # abandoned
    world.bug(500, 105, ("Closed", 130))
    result = only(world)
    assert tails(result) == {("", "L6"): ("done", 30, ("no_code",))}
    assert_adds_up(result, "", 130)


def test_unknown_containment_leaves_l7_unknown_not_open(tmp_path: Path) -> None:
    world = shipped(tmp_path)
    world.row(1, status="unknown", reason="no_clone")
    world.bug(500, 105, ("Closed", 130))
    result = only(world)
    assert tails(result) == {
        ("", "L6"): ("done", 30, ("unknown:no_clone",)),
        ("", "L7"): ("unknown", None, ("unknown:no_clone",)),
    }
    l7 = result.tails[-1]
    assert l7.start == us(130) and l7.end is None
    assert_adds_up(result, "", 130)  # unknown time is not invented
    # The real tag may be before the Bug closed: an unknown line's L6 is not summarized.
    stages = {r["stage"] for r in srs.summary(world.compute(), min_cell=1)}
    assert "L5" in stages and "L6" not in stages and "L7" not in stages


def test_unknown_containment_with_an_open_bug_keeps_l6_open_and_says_why(tmp_path: Path):
    world = shipped(tmp_path, as_of=500)
    world.row(1, status="unknown", reason="no_clone")
    world.bug(500, 105, ("Active", 110))
    result = only(world)
    assert tails(result) == {("", "L6"): ("open", 400, ("open", "unknown:no_clone"))}
    assert_adds_up(result, "", 500)


def test_unknown_trunk_change_makes_a_tagged_line_unknown(tmp_path: Path) -> None:
    world = shipped(tmp_path)
    world.change(301, 6, merged_at=99)
    world.tag(1, "R1", 150)
    world.row(6, status="unknown", reason="missing_commit")  # may belong to R1 or later
    result = only(world)
    assert tails(result)[("R1", "L7")] == ("unknown", None, ("unknown:missing_commit",))


def test_a_known_untagged_change_keeps_the_line_open_despite_unknown(tmp_path: Path) -> None:
    world = shipped(tmp_path)
    world.change(301, 7, merged_at=99, branch="release/1")
    world.row(7, branch="release/1", line="R1", status="untagged")
    world.row(1, status="unknown", reason="no_clone")
    result = only(world)
    assert tails(result)[("R1", "L7")] == ("open", 900, ("open",))
    # The trunk change may belong to the next major: it is not dropped.
    assert tails(result)[("", "L7")] == ("unknown", None, ("unknown:no_clone",))
    assert [s.line for s in result.tails if s.stage == "L7"] == ["R1", ""]


def test_change_missing_from_the_table_is_unknown_and_noted(tmp_path: Path) -> None:
    world = shipped(tmp_path)
    computed = world.compute()
    [result] = computed.srs
    assert tails(result)[("", "L7")] == ("unknown", None, ("unknown:not_in_table",))
    assert any("missing from the containment table" in n for n in computed.notes)


def test_untracked_changes_are_flagged(tmp_path: Path) -> None:
    world = shipped(tmp_path)
    world.change(301, 8, merged_at=99, branch="feature/x")
    world.tag(1, "R1", 150)
    world.row(8, branch="feature/x", status="untracked")
    assert tails(only(world))[("R1", "L7")] == ("done", 50, ("untracked_changes",))

    alone = shipped(tmp_path / "alone")
    alone.topics[-1]["changes"][0]["branch"] = "feature/x"
    alone.row(1, branch="feature/x", status="untracked")
    alone.rows[-1]["line"] = "Alice Smith"
    with pytest.raises(release_tail.TableError, match="untracked change has no line") as caught:
        alone.compute()
    assert "Alice" not in str(caught.value)
    alone.rows[-1]["line"] = ""
    assert tails(only(alone))[("", "L7")] == (
        "unknown",
        None,
        ("unknown:untracked", "untracked_changes"),
    )


def test_tag_before_the_last_task_closed_is_out_of_order(tmp_path: Path) -> None:
    world = shipped(tmp_path)
    world.tag(1, "R1", 97)
    world.bug(500, 90, ("Active", 92))  # open at the tag
    result = only(world)
    assert tails(result) == {
        ("R1", "L6"): ("done", 0, ("out_of_order", "open_at_release")),
        ("R1", "L7"): ("done", 0, ("out_of_order",)),
    }
    assert_adds_up(result, "R1", 100)


def test_tag_after_as_of_did_not_exist_yet(tmp_path: Path) -> None:
    world = shipped(tmp_path, as_of=140)
    world.tag(1, "R1", 150)  # a table written after the input's as_of
    computed = world.compute()
    assert tails(computed.srs[0])[("R1", "L7")] == ("open", 40, ("open",))
    assert any("tagged after as_of" in n for n in computed.notes)


def test_no_tails_while_l5_is_open_or_without_a_table(tmp_path: Path) -> None:
    world = shipped(tmp_path, as_of=90)  # Task 301 closes at 100
    world.tag(1, "R1", 85)
    result = only(world)
    assert result.tails == [] and result.stages[-1].status == "open"

    plain = shipped(tmp_path / "plain")
    plain.tag(1, "R1", 150)
    [result] = World.compute(plain).srs  # no table: L0 to L5 only
    assert result.tails == []


def test_summary_counts_each_line_once(tmp_path: Path) -> None:
    world = shipped(tmp_path)
    world.change(301, 2, merged_at=98, branch="release/1")
    world.tag(1, "R2", 300)
    world.tag(2, "R1", 200, branch="release/1")
    rows = {(r["team"], r["stage"]): r for r in srs.summary(world.compute(), min_cell=1)}
    assert rows[("Team A", "L7")]["count"] == 2
    assert rows[("Team A", "L7")]["p50_h"] == 150.0  # 100 and 200 hours
    assert rows[("Team A", "lead")]["p50_h"] == 100.0  # still origin to the end of L5
    order = [r["stage"] for r in srs.summary(world.compute(), min_cell=1)]
    assert order.index("L5") < order.index("L6") < order.index("L7") < order.index("lead")


def test_cli_writes_l6_and_l7_rows_with_their_line(tmp_path: Path) -> None:
    world = shipped(tmp_path)
    world.tag(1, "R1", 150)
    world.bug(500, 110, ("Closed", 170))
    paths = world.write_all()
    out = tmp_path / "stages.csv"
    args = ["srs", str(paths["input"]), "--view", str(paths["view"]), "--events",
            str(paths["events"]), "--config", str(paths["config"]), "--containment",
            str(paths["table"]), "-o", str(out)]  # fmt: skip
    assert main(args) == 0
    rows = list(csv.DictReader(io.StringIO(out.read_text())))
    assert [(r["line"], r["stage"]) for r in rows][-3:] == [("", "L5"), ("R1", "L6"), ("R1", "L7")]
    l6, l7 = rows[-2], rows[-1]
    assert (l6["name"], l6["end_utc"], l6["flags"]) == ("verify", t(150), "open_at_release")
    assert (l7["name"], l7["start_utc"], l7["end_utc"]) == ("release_tail", t(150), t(150))
    same = [*args[:-1], str(paths["table"]), "--overwrite"]
    assert main(same) == 2  # -o would overwrite the containment table


@pytest.mark.parametrize(
    ("edit", "message"),
    [
        (lambda text: text.replace("\ttagged\t", "\tunknown\t"), "only a tagged change"),
        (
            lambda text: text.replace("\ttagged\tR1.0\t" + t(150) + "\t", "\tunknown\t\t\t"),
            "reason must be one of",
        ),
        (lambda text: text.rstrip("\n") + "Alice Smith SRS-1234\n", "only an unknown change"),
        (lambda text: text.replace("change\t", "number\t", 1), "columns must be"),
        (lambda text: text.replace("\ttagged\t", "\tshipped\t"), "status must be"),
        (lambda text: text.replace(t(150), "2026-03-08"), "tag_at is not a time"),
        (lambda text: text + text.splitlines()[1] + "\n", "change repeats"),
        (lambda text: text.replace("\tR1.0\t", "\t\t"), "needs line and tag"),
        (lambda text: text.replace("1\tplatform", "x\tplatform"), "change is not a number"),
        (lambda text: text + "9\tonly\n", "cell count"),
    ],
)
def test_table_is_validated_without_echoing_cells(tmp_path: Path, edit, message) -> None:
    world = shipped(tmp_path)
    world.tag(1, "R1", 150)
    path = world.write_all()["table"]
    path.write_text(edit(path.read_text()), encoding="utf-8")
    with pytest.raises(release_tail.TableError, match=message) as caught:
        release_tail.read_table(path)
    for secret in ("Alice", "SRS-1234", "shipped", "2026-03-08", "R1.0"):
        assert secret not in str(caught.value)


def test_cli_bad_table_exits_2(tmp_path: Path, capsys) -> None:
    world = shipped(tmp_path)
    paths = world.write_all()
    paths["table"].write_text("change\n1\n", encoding="utf-8")
    args = ["srs", str(paths["input"]), "--view", str(paths["view"]), "--events",
            str(paths["events"]), "--config", str(paths["config"]), "--containment",
            str(paths["table"])]  # fmt: skip
    assert main(args) == 2
    assert "columns must be" in capsys.readouterr().err
