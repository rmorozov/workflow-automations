"""Flow per team and period of closing: medians, missing CI data, flags and team numbers."""

import csv
import datetime as dt
import io
import json

import pytest

from workflow_automations.cycle_time import model, trend
from workflow_automations.cycle_time.cli import main
from workflow_automations.cycle_time.spans import compute


def at(day, hours=0.0):
    moment = dt.datetime.fromisoformat(day).replace(tzinfo=dt.UTC) + dt.timedelta(hours=hours)
    return moment.isoformat()


FIRST_ID = 987001


class World:
    """Items that code for some hours, wait for review, pass CI and merge.

    With rework, the review ends in a -1 that a new patchset answers after ``rework`` hours.
    """

    def __init__(self, as_of="2026-12-15"):
        self.as_of, self.items, self.topics = at(as_of), [], []

    def add(self, day, *, coding=10, review=4, ci=2, rework=0, builds=True, **item):
        number = FIRST_ID + len(self.items)
        uploaded = coding
        events = [{"at": at(day, uploaded), "kind": "patchset", "patchset": 1}]
        t = uploaded + review
        if rework:
            events.append({"at": at(day, t), "kind": "vote", "value": -1, "reviewer": "p-1"})
            t += rework
            events.append({"at": at(day, t), "kind": "patchset", "patchset": 2})
        events.append({"at": at(day, t), "kind": "vote", "value": 2, "reviewer": "p-1"})
        merge = t + ci
        events.append({"at": at(day, merge), "kind": "merged"})
        build = {"id": number, "queued_at": at(day, t), "started_at": at(day, t)}
        build |= {"finished_at": at(day, merge), "result": "pass"}
        self.topics.append(
            {
                "id": f"topic-{number}",
                "name": f"MARKED-topic-{number}",
                "wi_ids": [number],
                "changes": [{"number": number, "repo": "r", "branch": "main", "events": events}],
                "builds": [build] if builds else [],
            }
        )
        self.item(day, closed_after=merge + 1, **item)
        return self.topics[-1]

    def item(self, day, closed_after=None, team="MARKED\\Team", type="Task", title="MARKED"):
        states = [{"rev": 1, "state": "Active", "at": at(day)}]
        if closed_after is not None:
            states.append({"rev": 2, "state": "Closed", "at": at(day, closed_after)})
        number = FIRST_ID + len(self.items)
        self.items.append(
            {"id": number, "type": type, "team": team, "title": title, "states": states}
        )

    def raw(self):
        return {
            "schema": model.SCHEMA,
            "version": 1,
            "as_of": self.as_of,
            "work_items": self.items,
            "topics": self.topics,
        }

    def trend(self, **options):
        return trend.compute_trend(compute(model.load(self.raw())), **options)

    def rows(self, **options):
        return {
            (r["team"], r["type"], r["period"]): r
            for r in self.trend(**options).rows
            if r["team"] != trend.ALL_TEAMS
        }


T = "MARKED\\Team"


def faster():
    """September: 5 slow items; October: none; November: 5 fast ones, two of them reworked."""
    world = World()
    for i in range(5):
        world.add(f"2026-09-0{i + 1}", coding=20 + i, review=10 + i, ci=4)
    for i in range(5):
        world.add(f"2026-11-0{i + 2}", coding=5, review=i + 1, ci=1, rework=3 if i < 2 else 0)
    return world


def test_a_team_that_gets_faster_by_month():
    rows = faster().rows()
    september, october = rows[T, "all", "2026-09"], rows[T, "all", "2026-10"]
    november = rows[T, "all", "2026-11"]
    assert (september["closed"], september["merged"]) == (5, 5)
    assert september["start_to_merge_p50_h"] == 22 + 12 + 4
    assert september["cycle_p50_h"] == 39
    assert (september["review_wait_p50_h"], september["ci_wait_p50_h"]) == (12, 4)
    assert (september["rework_p50_h"], september["rework_share"]) == (0, 0)
    assert october["closed"] == 0 and october["start_to_merge_p50_h"] is None
    # hours: 5+1+3+1, 5+2+3+1, 5+3+1, 5+4+1, 5+5+1
    assert november["start_to_merge_p50_h"] == 10
    assert (november["review_wait_p50_h"], november["ci_wait_p50_h"]) == (3, 1)
    assert november["rework_share"] == 0.4
    # An item without rework counts as zero, or a team that stops reworking wouldn't show it.
    assert november["rework_p50_h"] == 0


def test_iso_weeks_across_a_year_end():
    world = World(as_of="2027-01-12")
    for _ in range(5):
        world.add("2026-12-30")
        world.add("2027-01-04", coding=1)
    rows = world.rows(period="week")
    assert [key[2] for key in rows] == ["2026-W53", "2027-W01", "2027-W02"]
    assert rows[T, "all", "2026-W53"]["start_to_merge_p50_h"] == 16
    assert rows[T, "all", "2027-W01"]["start_to_merge_p50_h"] == 7


def test_the_closing_month_counts_not_the_starting_one():
    world = World()
    for _ in range(5):
        world.add("2026-10-31", coding=30)
    rows = world.rows()
    assert (T, "all", "2026-10") not in rows and rows[T, "all", "2026-11"]["closed"] == 5


def test_small_groups_are_withheld():
    world = faster()
    for _ in range(4):
        world.add("2026-10-05")
        world.add("2026-10-05", team="Small")
    result = world.trend()
    rows = {(r["team"], r["period"]): r for r in result.rows}
    october = rows[T, "2026-10"]
    assert october["flags"] == ["small"]
    hidden = {k: v for k, v in october.items() if k not in ("team", "type", "period", "flags")}
    assert {k: v for k, v in hidden.items() if v is not None} == {}
    assert "<5" in trend.trend_markdown(result)
    assert not any(team == "Small" for team, _ in rows)
    assert any(note.startswith("Teams that never closed 5") for note in result.notes)
    assert rows[trend.ALL_TEAMS, "2026-10"]["closed"] == 8


def test_few_merged_among_enough_closed_items():
    world = World()
    for i in range(6):
        world.add("2026-11-03") if i < 2 else world.item("2026-11-03", closed_after=8)
    row = world.rows()[T, "all", "2026-11"]
    assert row["closed"] == 6 and row["cycle_p50_h"] == 8
    assert row["merged"] is None and row["start_to_merge_p50_h"] is None
    assert row["ci_share"] is None and "small" in row["flags"]


def test_a_month_without_builds_breaks_the_split_only():
    world = World()
    for _ in range(5):
        world.add("2026-09-03", builds=False)
    for i in range(10):
        world.add("2026-10-05", builds=i < 7)
    rows = world.rows()
    september, october = rows[T, "all", "2026-09"], rows[T, "all", "2026-10"]
    assert september["start_to_merge_p50_h"] == 16 and september["ci_share"] == 0
    split = ("review_wait_p50_h", "ci_wait_p50_h", "rework_p50_h", "rework_share")
    assert [september[k] for k in split] == [None] * 4
    assert september["flags"] == ["ci_missing"]
    assert october["ci_share"] == 0.7 and october["flags"] == ["ci_gaps"]
    # The three without builds would count 0 CI hours; the split leaves them out.
    assert october["ci_wait_p50_h"] == 2


@pytest.mark.parametrize("days, share", [(3, 0.0), (0.5, 1.0)])
def test_an_item_that_lost_its_early_builds_is_not_split(days, share):
    world = World()
    for _ in range(5):
        topic = world.add("2026-11-03", coding=1, review=96)
        early = {"at": at("2026-11-03", 97 - days * 24), "kind": "vote", "value": 1}
        topic["changes"][0]["events"].insert(1, early | {"label": "Verified"})
    assert world.rows()[T, "all", "2026-11"]["ci_share"] == share


def test_only_required_labels_show_a_lost_build():
    world = World()
    for _ in range(5):
        topic = world.add("2026-11-03", coding=1, review=96)
        early = {"at": at("2026-11-03", 2), "kind": "vote", "value": 1, "label": "Priority"}
        topic["changes"][0]["events"].insert(1, early)
    raw = world.raw() | {"labels": {"mandatory": ["Verified"], "extra": []}}
    row = trend.compute_trend(compute(model.load(raw))).rows[0]
    assert row["ci_share"] == 1


def test_an_item_merged_before_it_was_started_is_not_measured():
    world = World()
    for _ in range(5):
        world.add("2026-11-03")
    for item in world.items:
        item["states"][0]["at"] = at("2026-11-03", 16.5)
    row = world.rows()[T, "all", "2026-11"]
    assert (row["closed"], row["merged"], row["flags"]) == (5, 0, ["late_start"])
    assert row["start_to_merge_p50_h"] is None


def test_current_and_recent_periods_are_flagged():
    world = World(as_of="2026-12-05")
    for month in ("09", "10", "11", "12"):
        for i in range(5):
            world.add(f"2026-{month}-01", coding=24 * 12 if i == 0 and month == "09" else 5)
            world.add(f"2026-{month}-01", coding=24 * 10 if month != "12" else 5)
    flags = {key[2]: row["flags"] for key, row in world.rows().items()}
    # One in ten takes about 10 days; November ended 4 days before the data does.
    assert flags == {"2026-09": [], "2026-10": [], "2026-11": ["unsettled"], "2026-12": ["partial"]}


def test_data_that_ends_with_the_month_has_no_empty_period():
    world = World(as_of="2026-12-01")
    for _ in range(5):
        world.add("2026-11-03")
    assert [key[2] for key in world.rows()] == ["2026-11"]
    assert world.rows()[T, "all", "2026-11"]["flags"] == ["unsettled"]


def test_work_in_progress_at_the_end_of_each_period():
    world = World(as_of="2026-12-11")
    for _ in range(5):
        world.add("2026-11-03")
        world.item("2026-10-22")  # still open
    world.item("2026-10-02", closed_after=24 * 40)  # open at the end of October only
    rows = world.rows(since=dt.date(2026, 10, 9), with_open=True)
    october = rows[T, "all", "2026-10"]
    assert (october["in_progress"], october["in_progress_age_p50_h"]) == (6, 240)
    assert rows[T, "all", "2026-11"]["in_progress"] == 5
    december = rows[T, "all", "2026-12"]
    assert (december["in_progress"], december["in_progress_age_p50_h"]) == (5, 24 * 50)


def test_work_in_progress_is_shown_only_when_asked():
    # One open item says nothing about whether all of them were landed.
    world = faster()
    world.item("2026-11-03")
    result = world.trend()
    assert {row["in_progress"] for row in result.rows} == {None}
    assert any("--with-open" in note for note in result.notes)
    text = trend.trend_markdown(result)
    assert "In progress" not in text and "can look faster than it is" in text


def test_with_open_but_nothing_open_is_questioned():
    asked = faster().trend(with_open=True)
    assert any("no item is open" in note for note in asked.notes)
    world = faster()
    world.item("2026-11-03")
    assert not any("no item is open" in note for note in world.trend(with_open=True).notes)


def bug(world, day, created=None, **item):
    """A Bug that nobody has started; ``created`` when ADO knows a day before its first state."""
    world.item(day, type="Bug", **item)
    world.items[-1]["states"][0]["state"] = "Proposed"
    if created:
        world.items[-1]["history"] = {"created_at": at(created), "changes": []}


def test_bugs_count_in_the_month_they_were_reported():
    world = World()
    for _ in range(10):
        world.add("2026-10-05")
        world.add("2026-11-03")
    world.add("2026-11-03", type="Bug")  # a fixed Bug counts, and isn't a merged Task
    for _ in range(5):
        bug(world, "2026-11-10")
    for _ in range(6):
        bug(world, "2026-11-10", created="2026-10-31")
    world.item("2026-11-10")  # an open Task is no Bug
    rows = world.rows(with_open=True)
    october, november = rows[T, "all", "2026-10"], rows[T, "all", "2026-11"]
    assert (october["bugs_reported"], october["bugs_per_10_tasks"]) == (6, 6)
    assert (november["bugs_reported"], november["bugs_per_10_tasks"]) == (6, 6)
    text = trend.trend_markdown(world.trend(with_open=True), with_open=True)
    assert "| Bugs reported | Bugs per 10 merged Tasks |" in text and "caused a Bug" in text


def test_the_bug_rate_counts_only_tasks_with_merged_code():
    world = World()
    for _ in range(5):
        world.add("2026-11-03")
        world.item("2026-11-03", closed_after=5)  # closed without code
        world.add("2026-11-03", type="Bug")
    assert world.rows(with_open=True)[T, "all", "2026-11"]["bugs_per_10_tasks"] == 10


@pytest.mark.parametrize(
    "tasks, bugs, shown", [(5, 0, (0, 0)), (5, 4, (None, None)), (4, 6, (6, None))]
)
def test_small_bug_counts_are_withheld(tasks, bugs, shown):
    world = World()
    for _ in range(tasks):
        world.add("2026-11-03")
    for _ in range(5):
        world.item("2026-11-03", closed_after=5)
    for _ in range(bugs):
        bug(world, "2026-11-10")
    row = world.rows(with_open=True)[T, "all", "2026-11"]
    assert (row["bugs_reported"], row["bugs_per_10_tasks"]) == shown


def test_bugs_are_shown_only_when_every_open_item_is_there():
    world = faster()
    for _ in range(5):
        bug(world, "2026-11-10")
    result = world.trend()
    assert {(r["bugs_reported"], r["bugs_per_10_tasks"]) for r in result.rows} == {(None, None)}
    text = trend.trend_markdown(result)
    assert "Bugs reported" not in text and "caused a Bug" not in text


def test_a_team_with_only_bugs_changes_nothing_without_open_items():
    plain, world = faster(), faster()
    for _ in range(5):
        bug(world, "2026-11-10", team="Only Bugs")
    assert world.trend() == plain.trend()
    early = faster()
    bug(early, "2026-07-10", team="Only Bugs")  # before the first shown month
    assert {r["team"] for r in early.trend(with_open=True).rows} == {T}


def test_a_bug_without_a_creation_date_counts_at_its_first_state():
    world = World()
    for _ in range(5):
        world.add("2026-10-05")
        world.item("2026-10-20", type="Bug", closed_after=24 * 20, team=" ")
        world.add("2026-11-03")
    rows = {(r["team"], r["period"]): r for r in world.trend(with_open=True).rows}
    assert rows[trend.NO_TEAM, "2026-11"]["closed"] == 5
    assert rows[trend.NO_TEAM, "2026-11"]["bugs_reported"] == 0
    assert rows[trend.ALL_TEAMS, "2026-10"]["bugs_reported"] == 5
    assert rows[trend.NO_TEAM, "2026-10"]["bugs_reported"] == 5


def test_a_task_merged_before_it_was_started_counts_in_the_bug_rate():
    world = World()
    for _ in range(5):
        world.add("2026-11-03")
        bug(world, "2026-11-10")
        world.items[-2]["states"][0]["at"] = at("2026-11-03", 16.5)
    row = world.rows(with_open=True)[T, "all", "2026-11"]
    assert (row["merged"], row["bugs_per_10_tasks"]) == (0, 10)


def test_bugs_of_a_file_that_ends_earlier():
    first = faster()
    for _ in range(5):
        bug(first, "2026-09-03")
    inputs = [model.load(first.raw())]
    for number, end in ((5000, "2026-09-20"), (6000, "2026-11-20")):
        other = World(as_of=end)
        for _ in range(5):
            bug(other, "2026-09-10", team="Only Bugs")
        raw = other.raw()
        for i, item in enumerate(raw["work_items"]):
            item["id"] = number + i
        inputs.append(model.load(raw))
    result = trend.compute_trend(compute(model.merge(inputs)), with_open=True, by_type=True)
    rows = {(r["team"], r["type"], r["period"][-2:]): r for r in result.rows}
    everyone = {m: rows[trend.ALL_TEAMS, "all", m] for m in ("09", "10", "11", "12")}
    assert [r["bugs_reported"] for r in everyone.values()] == [15, None, None, None]
    # Only September holds the end of the first Bug file; December is cut by the work itself.
    assert [m for m, r in everyone.items() if "partial" in r["flags"]] == ["09", "12"]
    assert "partial" not in rows[trend.ALL_TEAMS, "Task", "09"]["flags"]
    assert "partial" not in rows[T, "all", "09"]["flags"]
    assert rows[T, "all", "12"]["bugs_reported"] == 0


def test_bugs_name_no_team_in_shared_output(files, capsys):
    world, key = faster(), files.dir / "teams.tsv"
    for _ in range(5):
        bug(world, "2026-11-10", team="MARKED\\Only Bugs")
    assert main(["trend", files(world), "--with-open", "--team-key", str(key)]) == 0
    text = capsys.readouterr().out
    assert "Bugs reported" in text and "MARKED" not in text and "Only" not in key.read_text()


def test_bugs_by_type_and_of_a_team_without_rows():
    world = faster()
    for _ in range(5):
        bug(world, "2026-11-10")
        bug(world, "2026-11-10", team="Only Bugs")
    result = world.trend(with_open=True, by_type=True)
    november = {(r["team"], r["type"]): r for r in result.rows if r["period"] == "2026-11"}
    assert {k: r["bugs_reported"] for k, r in november.items()} == {
        (T, "all"): 5,
        (T, "Task"): None,
        (T, "Bug"): 5,
        (trend.ALL_TEAMS, "all"): 10,
        (trend.ALL_TEAMS, "Task"): None,
        (trend.ALL_TEAMS, "Bug"): 10,
    }
    assert november[trend.ALL_TEAMS, "all"]["bugs_per_10_tasks"] == 20
    assert november[T, "Bug"]["bugs_per_10_tasks"] is None


def test_items_closed_without_ever_being_active_are_counted():
    world = World()
    for _ in range(5):
        world.add("2026-11-03")
        world.item("2026-11-03", closed_after=9)
        world.items[-1]["states"][0]["state"] = "Proposed"
    result = world.trend()
    assert result.rows[0]["closed"] == 5
    assert any(n.startswith("Left out, closed but never Active") for n in result.notes)
    assert any(n.endswith("start: 5") for n in result.notes)


def test_setting_active_just_before_the_upload_shows_in_the_first_upload_time():
    world = World()
    for _ in range(5):
        world.add("2026-10-05", coding=40)
        world.add("2026-11-03", coding=0.1)
    rows = world.rows()
    assert rows[T, "all", "2026-10"]["first_upload_p50_h"] == 40
    assert rows[T, "all", "2026-11"]["first_upload_p50_h"] == 0.1
    assert rows[T, "all", "2026-11"]["late_start_share"] == 0


def test_items_still_open_unsettle_the_period_they_started_in():
    world = World()
    for _ in range(6):
        world.add("2026-10-05", coding=60)
        world.add("2026-11-10", coding=1, review=1)
        world.item("2026-11-10")
    rows = world.rows()
    assert rows[T, "all", "2026-10"]["flags"] == []
    assert rows[T, "all", "2026-11"]["flags"] == ["unsettled"]


def test_setting_active_late_is_shown():
    world = World()
    for i in range(10):
        world.add("2026-11-03")
        if i < 2:
            world.items[-1]["states"][0]["at"] = at("2026-11-03", 15)
    row = world.rows()[T, "all", "2026-11"]
    assert row["late_start_share"] == 0.2 and row["flags"] == ["late_start"]


@pytest.mark.parametrize("vote_after, share", [(0.5, 1), (3, 0)])
def test_an_item_that_lost_its_last_build_is_not_split(vote_after, share):
    world = World()
    for _ in range(5):
        topic = world.add("2026-11-03", ci=80)
        build = topic["builds"][0]
        build |= {"finished_at": at("2026-11-03", 15), "result": "fail"}
        vote = {
            "at": at("2026-11-03", 15 + vote_after),
            "kind": "vote",
            "value": 1,
            "label": "Verified",
        }
        topic["changes"][0]["events"].insert(-1, vote)
    assert world.rows()[T, "all", "2026-11"]["ci_share"] == share


def test_a_vote_after_the_merge_says_nothing_about_lost_builds():
    world = World()
    for _ in range(5):
        topic = world.add("2026-11-03")
        world.items[-1]["states"][1]["at"] = at("2026-11-08")
        vote = {"at": at("2026-11-06"), "kind": "vote", "value": 1, "label": "Nightly"}
        topic["changes"][0]["events"].append(vote)
    assert world.rows()[T, "all", "2026-11"]["ci_share"] == 1


def test_the_share_of_a_withheld_group_is_withheld():
    world = World()
    for i in range(10):
        world.add("2026-11-03", builds=i < 2)
    row = world.rows()[T, "all", "2026-11"]
    assert row["ci_share"] is None and row["flags"] == ["ci_missing"]


def test_combined_files_keep_their_own_end():
    first, second = World(as_of="2026-11-20"), World(as_of="2026-12-15")
    for _ in range(5):
        first.add("2026-11-03")
        second.add("2026-11-03", team="Second")
    for _ in range(5):
        second.item("2026-11-04", team="Second")
    raw = second.raw()
    for i, (item, topic) in enumerate(zip(raw["work_items"], raw["topics"], strict=False)):
        item["id"] = 5000 + i
        topic |= {"id": f"second-{i}", "wi_ids": [5000 + i]}
    data = model.merge([model.load(first.raw()), model.load(raw)])
    result = trend.compute_trend(compute(data), with_open=True)
    open_now = {(r["team"], r["period"]): r["in_progress"] for r in result.rows}
    assert open_now["Second", "2026-12"] == 5 and open_now[trend.ALL_TEAMS, "2026-12"] is None
    flags = {(r["team"], r["period"]): r["flags"] for r in result.rows}
    assert flags[T, "2026-11"] == ["partial"] and flags["Second", "2026-11"] == ["unsettled"]
    assert flags[trend.ALL_TEAMS, "2026-11"] == ["partial"]
    assert (T, "2026-12") not in flags and ("Second", "2026-12") in flags


def test_a_team_named_like_the_total_is_refused():
    world = World()
    world.add("2026-11-03", team=trend.ALL_TEAMS)
    with pytest.raises(model.InputError, match="All teams"):
        world.trend()


def test_start_month_leaves_earlier_items_out():
    assert [key[2] for key in faster().rows(since=dt.date(2026, 10, 15))] == [
        "2026-10",
        "2026-11",
        "2026-12",
    ]


def test_types_apart_and_what_is_left_out():
    world = World()
    for i in range(10):
        world.add("2026-11-03", type="Bug" if i < 5 else "Task", coding=1 if i < 5 else 9)
    world.add("2026-11-03", type="Epic")
    world.add("2026-11-03", title="[Decomposition] MARKED")
    result = world.trend(by_type=True)
    november = {r["type"]: r for r in result.rows if r["period"] == "2026-11"}
    assert {k: r["closed"] for k, r in november.items()} == {"all": 10, "Task": 5, "Bug": 5}
    assert november["Bug"]["start_to_merge_p50_h"] == 7
    assert november["Task"]["start_to_merge_p50_h"] == 15
    assert sum("fewer than 5" in note for note in result.notes) == 2


def test_nothing_closed():
    world = World()
    world.item("2026-11-03")
    assert "No closed Task or Bug" in trend.trend_markdown(world.trend())


# --- the command ---------------------------------------------------------------------------


@pytest.fixture
def files(tmp_path):
    def write(world):
        (tmp_path / "input.json").write_text(json.dumps(world.raw()))
        return str(tmp_path / "input.json")

    write.dir = tmp_path
    return write


@pytest.mark.parametrize("extra", [[], ["--csv"]])
def test_shared_output_names_nothing(files, capsys, extra):
    world = faster()
    for _ in range(5):
        world.add("2026-11-03", team="MARKED\\Second")
    world.add("2026-11-03", type="Epic", team="MARKED\\Hidden")
    world.add("2026-11-03", title="[Decomposition] MARKED")
    world.add("2026-11-03", team="MARKED\\Hidden")
    source, key, out = files(world), files.dir / "teams.tsv", files.dir / "out"
    assert main(["trend", source, "--team-key", str(key), "-o", str(out), *extra]) == 0
    text = out.read_text() + capsys.readouterr().err
    assert "9870" not in text and all(w in text for w in ("neither", "decomp", "never closed"))
    assert "MARKED" not in text and "topic" not in text and str(files.dir) not in text
    assert "T1" in text and "T2" in text and trend.ALL_TEAMS in text
    names = trend.read_team_key(key)
    assert sorted(names) == ["MARKED\\Second", "MARKED\\Team"]
    assert sorted(names.values()) == ["T1", "T2"]


def test_team_numbers_stay_when_a_team_is_added(files, capsys):
    world, key = faster(), files.dir / "teams.tsv"
    assert main(["trend", files(world), "--team-key", str(key)]) == 0
    before = capsys.readouterr().out
    for _ in range(5):
        world.add("2026-11-03", team="AAA first")
    assert main(["trend", files(world), "--team-key", str(key), "--csv"]) == 0
    rows = list(csv.DictReader(io.StringIO(capsys.readouterr().out)))
    assert "## T1" in before
    assert key.read_text() == "key\tteam\nT1\tMARKED\\Team\nT2\tAAA first\n"
    assert [r["team"] for r in rows if r["period"] == "2026-09"] == ["T1", "T2", trend.ALL_TEAMS]
    assert next(r for r in rows if r["team"] == "T1")["start_to_merge_p50_h"] == "38.0"


@pytest.mark.parametrize(
    "text",
    [
        "",
        "team\tkey\n",
        "key\tteam\nX\ta\n",
        "key\tteam\nT1\ta\nT1\tb\n",
        "key\tteam\nT1\tAll teams\n",
    ],
)
def test_a_broken_team_key_is_refused_and_kept(files, capsys, text):
    key = files.dir / "teams.tsv"
    key.write_text(text)
    assert main(["trend", files(faster()), "--team-key", str(key)]) == 2
    assert key.read_text() == text and capsys.readouterr().out == ""


def test_new_numbers_do_not_follow_the_names():
    teams = [f"team {i:03}" for i in range(50)]
    assert list(trend.extend_team_key({}, teams)) != teams


def test_a_team_key_in_another_encoding_is_refused(files, capsys):
    key = files.dir / "teams.tsv"
    key.write_bytes("key\tteam\nT1\tMüller\n".encode("cp1252"))
    assert main(["trend", files(faster()), "--team-key", str(key)]) == 2
    assert "not UTF-8" in capsys.readouterr().err


def test_files_are_not_overwritten(files, capsys):
    source, out = files(faster()), files.dir / "out.md"
    out.write_text("old")
    key = files.dir / "teams.tsv"
    assert main(["trend", source, "-o", str(out), "--team-key", str(key)]) == 2
    assert out.read_text() == "old" and not key.exists()
    assert main(["trend", source, "--team-key", source]) == 2
    assert main(["trend", source, "-o", str(out), "--team-key", str(out), "--overwrite"]) == 2
    assert out.read_text() == "old"
    assert main(["trend", source, "-o", str(out), "--overwrite", "--from", "2026-11"]) == 0
    assert "2026-10" not in out.read_text()


@pytest.mark.parametrize("value", ["2026", "2026-13", "November"])
def test_a_bad_start_month_is_refused(value):
    with pytest.raises(SystemExit):
        main(["trend", "x.json", "--from", value])


# --- how far the numbers can be trusted, the gate and the work by its start (CT-037) --------


def test_first_upload_to_merge_does_not_need_an_honest_active():
    world = World()
    for _ in range(5):
        world.add("2026-10-05", coding=40, review=8)
        world.add("2026-11-03", coding=40, review=8)
    for item in world.items[1::2]:
        item["states"][0]["at"] = at("2026-11-03", 49.5)  # half an hour before the merge
    rows = world.rows()
    october, november = rows[T, "all", "2026-10"], rows[T, "all", "2026-11"]
    assert (october["start_to_merge_p50_h"], november["start_to_merge_p50_h"]) == (50, 0.5)
    assert october["upload_to_merge_p50_h"] == november["upload_to_merge_p50_h"] == 10
    for item in world.items[1::2]:  # Active only after the merge
        item["states"][0]["at"] = at("2026-11-03", 50.5)
    november = world.rows()[T, "all", "2026-11"]
    assert november["start_to_merge_p50_h"] is None and november["upload_to_merge_p50_h"] == 10


def test_better_links_are_flagged_because_they_move_the_hours():
    world = World()
    for day, linked in (("2026-09-03", 5), ("2026-10-05", 10), ("2026-11-03", 10)):
        for i in range(10):
            topic = world.add(day, coding=60 if i < 5 else 10)
            if i >= linked:
                topic["wi_ids"] = []
    rows = world.rows()
    shares = [rows[T, "all", f"2026-{month}"]["code_share"] for month in ("09", "10", "11")]
    assert shares == [0.5, 1, 1]
    flags = [rows[T, "all", f"2026-{month}"]["flags"] for month in ("09", "10", "11")]
    assert flags == [[], ["code_share_moved"], []]
    # Nothing got faster; only the quick items became visible.
    hours = [rows[T, "all", f"2026-{m}"]["start_to_merge_p50_h"] for m in ("09", "10")]
    assert hours[0] > hours[1]


@pytest.mark.parametrize("case", ["closed before the merge", "another topic open", "abandoned"])
def test_items_closed_with_open_code_are_flagged(case):
    world = World()
    for i in range(10):
        topic = world.add("2026-11-03")
        if i:
            continue
        if case == "closed before the merge":
            world.items[-1]["states"][-1]["at"] = at("2026-11-03", 15)
            continue
        late = {"at": at("2026-11-03", 12), "kind": "patchset", "patchset": 1}
        events = [late] if case == "another topic open" else [late, late | {"kind": "abandoned"}]
        change = {"number": 5, "repo": "r", "branch": "main", "events": events}
        extra = {"id": "x", "name": "x", "wi_ids": topic["wi_ids"], "changes": [change]}
        world.topics.append(extra | {"builds": []})
    row = world.rows()[T, "all", "2026-11"]
    open_code = case != "abandoned"
    assert row["open_code_share"] == (0.1 if open_code else 0)
    assert row["flags"] == (["closed_early"] if open_code else [])


def test_the_gate_of_a_month():
    world = World()
    for i in range(5):
        topic = world.add("2026-11-03", ci=4)  # queued at the approval
        topic["builds"][0]["started_at"] = at("2026-11-03", 15)
        if i < 2:  # an earlier run on the same patchset
            extra = {"id": 5 + i, "queued_at": at("2026-11-03", 10), "result": "pass"}
            times = {"started_at": at("2026-11-03", 10), "finished_at": at("2026-11-03", 11)}
            topic["builds"].insert(0, extra | times)
    row = world.rows()[T, "all", "2026-11"]
    assert row["ci_sessions_per_item"] == 1.4
    assert (row["ci_queue_p50_h"], row["ci_run_p50_h"], row["ci_session_p90_h"]) == (1, 3, 4)
    assert row["ci_replaced_share"] == 0
    assert (row["half_gate_least_h"], row["half_gate_most_h"]) == (2, 2)
    for topic in world.topics:
        topic["changes"][0]["events"].insert(
            1, {"at": at("2026-11-03", 10.5), "kind": "patchset", "patchset": 2}
        )
    # The two short runs lost their second half, of 5 * 3 + 2 hours in all.
    assert world.rows()[T, "all", "2026-11"]["ci_replaced_share"] == round(1 / 17, 2)


def test_the_gate_needs_ci_data_and_enough_items():
    world = World()
    for i in range(8):
        world.add("2026-11-03", builds=i < 4)
    row = world.rows()[T, "all", "2026-11"]
    assert {row[c] for c in trend.GATE_COLUMNS if c != "ci_share"} == {None}


def test_work_by_its_start_keeps_what_never_got_done():
    world = World(as_of="2026-12-20")
    for _ in range(6):
        world.add("2026-10-05", coding=5)  # done on the first day
    for _ in range(2):
        world.add("2026-10-05", coding=24 * 20)
    world.item("2026-10-05", closed_after=24 * 8)  # no code: done when closed
    world.item("2026-10-05")  # still open
    for _ in range(5):
        world.add("2026-11-23", coding=5)
    result = world.trend(with_open=True)
    rows = {r["period"]: r for r in result.rows}
    october, november = rows["2026-10"], rows["2026-11"]
    assert october["started"] == 10
    assert [october[f"done_{d}d_share"] for d in (7, 14, 28)] == [0.6, 0.7, 0.9]
    # November ended 19 days before the data does: too early to say anything about 28 days.
    assert [november[f"done_{d}d_share"] for d in (7, 14, 28)] == [1, 1, None]
    text = trend.trend_markdown(result, with_open=True)
    assert "**Work by the period it was started in**" in text
    assert "| 2026-10 | 10 | 60% | 70% | 90% |" in text


def test_work_by_its_start_is_shown_only_with_the_open_items():
    result = faster().trend()
    assert {row["started"] for row in result.rows} == {None}
    text = trend.trend_markdown(result)
    assert "started in" not in text and "**CI gate, by the period of closing**" in text


def test_every_column_is_in_one_table_of_the_report():
    text = trend.trend_markdown(faster().trend(with_open=True), with_open=True)
    for column, heading in trend.HEADINGS.items():
        if column not in ("type", "period"):
            assert text.count(f"| {heading} |") == 1 or text.count(f" {heading} |") == 1, heading
    assert set(trend.HEADINGS) == set(trend.COLUMNS) - {"team"}


def test_a_small_number_of_items_with_code_is_not_given_away_by_its_share():
    world = World()
    for i in range(10):
        if i < 3:
            world.add("2026-11-03")
        else:
            world.item("2026-11-03", closed_after=20)
    row = world.rows()[T, "all", "2026-11"]
    assert (row["closed"], row["merged"], row["code_share"]) == (10, None, None)


def test_open_work_with_one_merged_topic_is_not_done():
    world = World(as_of="2026-12-20")
    for i in range(10):
        topic = world.add("2026-10-05")
        if i >= 5:
            world.items[-1]["states"] = world.items[-1]["states"][:1]
            late = {"at": at("2026-10-06"), "kind": "patchset", "patchset": 1}
            change = {"number": 50 + i, "repo": "r", "branch": "main", "events": [late]}
            extra = {"id": f"x{i}", "name": f"x{i}", "wi_ids": topic["wi_ids"], "builds": []}
            world.topics.append(extra | {"changes": [change]})
    row = world.rows(with_open=True)[T, "all", "2026-10"]
    assert [row[f"done_{d}d_share"] for d in (7, 14, 28)] == [0.5, 0.5, 0.5]


def test_a_merge_before_the_first_active_did_not_finish_the_work():
    world = World(as_of="2026-12-20")
    for _ in range(5):
        world.add("2026-10-05")
        states = world.items[-1]["states"]
        states[0]["at"], states[-1]["at"] = at("2026-10-06", 1), at("2026-10-16", 1)
    row = world.rows(with_open=True)[T, "all", "2026-10"]
    assert [row[f"done_{d}d_share"] for d in (7, 14, 28)] == [0, 1, 1]


def test_the_sessions_of_one_item_are_not_enough_for_a_median():
    world = World()
    for i in range(5):
        topic = world.add("2026-11-03", ci=4)
        build = topic["builds"][0]
        if i:
            del build["started_at"]
            continue
        topic["builds"] += [build | {"id": 90 + n} for n in range(5)]
    row = world.rows()[T, "all", "2026-11"]
    assert row["ci_queue_p50_h"] is row["ci_run_p50_h"] is row["ci_replaced_share"] is None
    assert row["ci_session_p90_h"] == 4


def test_the_share_with_code_of_a_small_team_moves_by_chance():
    world = World()
    for day, coded in (("2026-10-05", 9), ("2026-11-03", 7)):
        for i in range(10):
            topic = world.add(day)
            if i >= coded:
                topic["wi_ids"] = []
    rows = world.rows()
    assert [rows[T, "all", f"2026-{m}"]["code_share"] for m in (10, 11)] == [0.9, 0.7]
    assert rows[T, "all", "2026-11"]["flags"] == []


def test_links_to_items_outside_the_input_give_one_warning():
    world = World()
    for number in (900, 901, 901):
        world.add("2026-11-03")["wi_ids"] = [number]
    (warning,) = model.load(world.raw()).warnings
    assert warning.startswith("2 work items that topics link are not in the input, such as 900")
