"""Release view of value shipped per period (CT-019), on one hand-derived synthetic release.

Times are hours after test_srs.BASE. The release R1 is planned at hour 100, cut off at 500
and released at 700; the data is as of 1000. Each expected value below is derived by hand
from the scenario in ``world`` against docs/specs/value-stream.md#release-metrics.

BRQs (all moved into the release iteration at hour 10 unless said otherwise):

- 101: SRS 201 and 202 both tagged on R1 by the release date: shipped. Must-must at
  planning, goal 900, rank 1. SRS 209 is created after the cut-off: out of scope.
- 102: SRS 203 tagged, SRS 204 untagged on trunk: partial. Must-must at planning, goals 900
  and 901, rank 2.
- 103: SRS 205's cherry-pick to R1 is first tagged after the release (R1.1): missed. Goal 901,
  rank 2 (tied with 102). Moved to R2 at hour 450: spill-over, in L5 at the cut-off.
- 104: SRS 206's trunk change has unknown containment: unknown. Rank 0: unranked.
- 105: never decomposed: missed, no SRS. No rank.
- 106: moved in at 200: a late addition, shipped; must-must tag added at 250.
- 107: never in the release iteration: in no set.
- 108: SRS 208 has no code, its Task closed by the cut-off and the config lists it:
  shipped. Must-must tag added at 300 (after planning), rank 3.
"""

from __future__ import annotations

import csv
import io
import json
from pathlib import Path

import pytest
from test_release_tail import TRUNK, Release
from test_srs import ROOT, H, t, task, uid, us

from workflow_automations.cycle_time import events as stage_events
from workflow_automations.cycle_time import execution_view, model, release, release_tail
from workflow_automations.cycle_time.cli import main

R1 = ROOT + "\\R1"
R2 = ROOT + "\\R2"
GOAL = "System.LinkTypes.Hierarchy-Reverse"
CONFIG = {
    "schema": release.CONFIG_SCHEMA,
    "version": 1,
    "release_iteration": R1,
    "release_iteration_roots": [ROOT],
    "line": "R1",
    "lines": ["R0", "R1", "R2"],
    "trunk": TRUNK,
    "planning_date": t(100),
    "cutoff": t(500),
    "release_date": t(700),
    "must_must_tag": "MustMust",
    "no_code_ids": [308],
    "critical_fix_tag": "CriticalFix",
    "previous_line": "R0",
    "goal_link_type": GOAL,
}


def feature(
    ado_id: int,
    moves=((10, R1),),
    tags=(),
    ranks=(),
    goals=(),
) -> dict:
    """A BRQ's history: iteration moves, tags added (at, tag), ranks (at, value), goal links."""
    changes: list[dict] = []
    for at, path in moves:
        changes.append({"at": at, "field": "iteration", "value": path})
    for at, tag in tags:
        changes.append({"at": at, "field": "tags", "added": [tag]})
    for at, value in ranks:
        changes.append({"at": at, "field": "rank", "value": value})
    for at, target in goals:
        changes.append(
            {"at": at, "field": "link", "action": "added", "rel": GOAL, "target": target}
        )
    changes.sort(key=lambda c: c["at"])
    for rev, change in enumerate(changes, start=2):
        change["rev"] = rev
        change["at"] = t(change["at"])
    return {"id": ado_id, "type": "Feature", "history": {"created_at": t(0), "changes": changes}}


class ReleaseWorld(Release):
    """test_release_tail's Release with BRQ histories and the release config."""

    def __init__(self, tmp: Path, as_of: float = 1000, config: dict | None = None) -> None:
        super().__init__(tmp, as_of)
        self.config = dict(CONFIG if config is None else config)

    def add_feature(self, ado_id: int, **history) -> None:
        self.spec.append(feature(ado_id, **history))
        self.view_spec.append((uid(ado_id), ado_id, "Feature", "", ""))

    def add_req(self, srs_id: int, brq_id: int, created: float = 20) -> None:
        self.add_srs(srs_id, created, brq_id)

    def coded(
        self,
        wi_id: int,
        srs_id: int,
        merged_at: float,
        active: float = 200,
        closed: float | None = None,
        branch: str = TRUNK,
        created: float = 150,
    ) -> None:
        """A Task linked to the SRS, Active at ``active``, whose one change (same number
        as the Task) is uploaded at ``merged_at - 5`` and merged at ``merged_at``."""
        closed = merged_at + 5 if closed is None else closed
        self.add_task(task(wi_id, created, ("Active", active), ("Closed", closed)), (srs_id,))
        self.change(wi_id, wi_id, merged_at, branch=branch)

    def critical_bug(self, wi_id: int, tagged: bool, active: float, merged_at: float) -> None:
        raw = task(wi_id, active - 1, ("Active", active), ("Closed", merged_at + 5))
        raw["type"] = "Bug"
        if tagged:
            raw["history"]["changes"] = [
                {"rev": 2, "at": t(active), "field": "tags", "added": ["criticalfix"]}
            ]
        self.work.append(raw)
        self.topics.append(
            {"id": f"topic-{wi_id}", "name": f"wi-{wi_id}", "wi_ids": [wi_id], "changes": []}
        )
        self.change(wi_id, wi_id, merged_at, branch="release/R0")

    def compute_release(self) -> release.Release:
        paths = self.write_all()
        cfg = self.tmp / "release.json"
        cfg.write_text(json.dumps(self.config), encoding="utf-8")
        return release.compute_release(
            model.read(paths["input"]),
            execution_view.read(paths["view"]),
            stage_events.read(paths["events"]),
            release.read_config(cfg),
            release_tail.read_table(paths["table"]),
            release.read_extras(paths["table"]),
        )


def world(tmp: Path) -> ReleaseWorld:
    w = ReleaseWorld(tmp)
    w.add_feature(101, tags=[(5, "MustMust")], ranks=[(5, 1)], goals=[(5, 900)])
    w.add_req(201, 101)
    w.coded(301, 201, merged_at=400)
    w.tag(301, "R1", 650)
    w.add_req(202, 101)
    w.coded(302, 202, merged_at=450)
    w.tag(302, "R1", 650)
    w.bug(500, 460, ("Active", 470), ("Closed", 520), srs_id=202)
    w.add_req(209, 101, created=600)  # after the cut-off: out of scope
    w.coded(309, 209, merged_at=900, active=850, created=800)
    w.row(309, status="untagged")

    w.add_feature(102, tags=[(5, "MustMust")], ranks=[(5, 2)], goals=[(5, 900), (6, 901)])
    w.add_req(203, 102)
    w.coded(303, 203, merged_at=300)
    w.tag(303, "R1", 650)
    w.add_req(204, 102)
    w.coded(304, 204, merged_at=480)
    w.row(304, status="untagged")

    w.add_feature(103, moves=[(10, R1), (450, R2)], ranks=[(5, 2)], goals=[(5, 901)])
    w.add_req(205, 103)
    w.coded(305, 205, merged_at=590, active=350, closed=600, branch="release/R1", created=300)
    w.row(305, branch="release/R1", line="R1", status="tagged", tag="R1.1", tag_at=t(800))

    w.add_feature(104, ranks=[(5, 0)])
    w.add_req(206, 104)
    w.coded(306, 206, merged_at=420)
    w.row(306, status="unknown", reason="no_clone")

    w.add_feature(105)

    w.add_feature(106, moves=[(150, ROOT + "\\Backlog"), (200, R1)], tags=[(250, "MustMust")])
    w.add_req(207, 106)
    w.coded(307, 207, merged_at=350)
    w.tag(307, "R1", 650)

    w.add_feature(107, moves=[(10, ROOT + "\\Backlog")])

    w.add_feature(108, tags=[(300, "MustMust")], ranks=[(5, 3)])
    w.add_req(208, 108)
    w.add_task(task(308, 150, ("Active", 300), ("Closed", 400)), (208,), topic=False)

    # Minor-release load: only 600 is a critical fix shipped in a minor of R0 in the period.
    w.critical_bug(600, tagged=True, active=250, merged_at=290)
    w.row(600, branch="release/R0", line="R0", status="tagged", tag="R0.1", tag_at=t(300))
    w.critical_bug(601, tagged=True, active=20, merged_at=40)
    w.row(601, branch="release/R0", line="R0", status="tagged", tag="R0.0", tag_at=t(50))
    w.critical_bug(602, tagged=False, active=250, merged_at=290)
    w.row(602, branch="release/R0", line="R0", status="tagged", tag="R0.1", tag_at=t(300))
    return w


def by_id(result: release.Release) -> dict[int, release.BrqResult]:
    return {b.id: b for b in result.brqs}


def test_sets_are_fixed_at_the_planning_date(tmp_path: Path) -> None:
    result = world(tmp_path).compute_release()
    brqs = by_id(result)
    assert sorted(b.id for b in result.planned) == [101, 102, 103, 104, 105, 108]
    assert [b.id for b in result.late] == [106]
    assert 107 not in brqs
    assert brqs[106].entered == us(200)


def test_brq_states_follow_their_srs_in_the_release_tag(tmp_path: Path) -> None:
    brqs = by_id(world(tmp_path).compute_release())
    assert {i: b.state for i, b in brqs.items()} == {
        101: "shipped",
        102: "partial",
        103: "missed",
        104: "unknown",
        105: "missed",
        106: "shipped",
        108: "shipped",
    }
    assert [s.id for s in brqs[101].srs] == [201, 202]  # 209 is out of scope
    assert brqs[105].flags == ("no_srs",) and brqs[105].srs == []
    assert brqs[103].srs[0].flags == ("shipped_later",)
    assert brqs[104].srs[0].flags == ("unknown:no_clone",)
    assert brqs[108].srs[0].state == "in" and brqs[108].srs[0].flags == ("no_code",)


def test_delivery_share_counts_shipped_only_and_prints_the_rest(tmp_path: Path) -> None:
    text = release.markdown(world(tmp_path).compute_release())
    assert "| All planned | 6 | 2 | 33% | 1 | 2 | 1 |" in text


def test_must_must_lists_what_did_not_ship_and_what_was_marked_later(tmp_path: Path) -> None:
    result = world(tmp_path).compute_release()
    brqs = by_id(result)
    assert brqs[101].must_must == brqs[102].must_must == "planning"
    assert brqs[106].must_must == brqs[108].must_must == "after_planning"
    text = release.markdown(result)
    assert "| Must-must at planning | 2 | 1 | 50% | 1 | 0 | 0 |" in text
    assert "Not shipped: #102 (partial)\n" in text
    assert "Marked after planning: #106 (shipped), #108 (shipped)\n" in text


def listed(tmp_path: Path, *ids: int) -> release.Release:
    w = world(tmp_path)
    w.config = {k: v for k, v in CONFIG.items() if k != "must_must_tag"} | {"must_must_ids": [*ids]}
    return w.compute_release()


def test_must_must_from_a_list_ignores_tags_and_names_what_was_not_planned(tmp_path: Path) -> None:
    result = listed(tmp_path, 108, 103, 106, 107, 999)
    brqs = by_id(result)
    # 101 and 102 carry the tag but aren't listed; 108 was tagged after planning but is listed.
    assert {i for i, b in brqs.items() if b.must_must == "planning"} == {103, 108}
    assert {i for i, b in brqs.items() if b.must_must == "after_planning"} == {106}
    text = release.markdown(result)
    # 999 isn't in the input: a promise that can't be looked up is unknown, not left out.
    assert "| Must-must at planning | 3 | 1 | 33% | 0 | 1 | 1 |" in text
    assert "Not shipped: #103 (missed), #999 (unknown)\n" in text
    assert "moved in after planning: #106 (shipped); in no set: #107.\n" in text
    assert "Marked after planning" not in text
    assert "| must_must | unavailable" not in text


def test_a_list_and_a_tag_that_agree_give_the_same_number(tmp_path: Path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    by_tag = world(tmp_path / "a").compute_release()
    by_list = listed(tmp_path / "b", 101, 102)
    row = "| Must-must at planning | 2 | 1 | 50% | 1 | 0 | 0 |"
    assert row in release.markdown(by_tag) and row in release.markdown(by_list)
    assert "moved in after planning: none; in no set: none.\n" in release.markdown(by_list)


def test_author_time_counts_listed_brqs_as_must_must(tmp_path: Path) -> None:
    for name in ("tag", "all", "two"):
        (tmp_path / name).mkdir()
    by_tag = world(tmp_path / "tag").compute_release().author_hours
    # The four BRQs that carry the tag, two of them only after planning.
    assert listed(tmp_path / "all", 101, 102, 106, 108).author_hours == by_tag
    two = listed(tmp_path / "two", 101, 102).author_hours
    moved = 145 + 100  # the time on 106 and 108
    assert two["must_must"] == by_tag["must_must"] - moved
    assert two["other"] == by_tag["other"] + moved


def test_goal_coverage_counts_two_goals_once_each_and_once_in_total(tmp_path: Path) -> None:
    result = world(tmp_path).compute_release()
    groups = release.goal_groups(result.brqs)
    assert {g: sorted(b.id for b in bs) for g, bs in groups.items()} == {
        900: [101, 102],
        901: [102, 103],
        None: [104, 105, 108],
    }
    text = release.markdown(result)
    assert "| #900 | 2 | 1 | 50% | 1 | 0 | 0 |" in text
    assert "| #901 | 2 | 0 | 0% | 1 | 1 | 0 |" in text
    assert "| No goal | 3 | 1 | 33% | 0 | 1 | 1 |" in text
    assert "| Total | 6 | 2 | 33% | 1 | 2 | 1 |" in text


def test_rank_share_ranks_one_above_two_and_keeps_unranked_apart(tmp_path: Path) -> None:
    result = world(tmp_path).compute_release()
    brqs = by_id(result)
    # Values 1, 2, 2, 3: competition positions 1, 2, 2, 4. Zero and no value are unranked.
    assert {i: b.position for i, b in brqs.items()} == {
        101: 1,
        102: 2,
        103: 2,
        104: None,
        105: None,
        106: None,  # late additions are not ranked
        108: 4,
    }
    text = release.markdown(result)
    assert "| Top 10 | 4 | 2 | 50% | 1 | 1 | 0 |" in text
    assert "| Unranked | 2 | 0 | 0% | 0 | 1 | 1 |" in text


def test_spill_over_stays_in_the_denominator_with_its_stage_at_the_cut_off(
    tmp_path: Path,
) -> None:
    result = world(tmp_path).compute_release()
    spill = [b for b in result.planned if b.spill_over]
    assert [(b.id, b.state, b.stage_at_cutoff) for b in spill] == [(103, "missed", "L5")]
    assert 103 in [b.id for b in result.planned]
    assert "| #103 | missed | L5 |" in release.markdown(result)


def test_late_addition_is_listed_but_not_counted(tmp_path: Path) -> None:
    text = release.markdown(world(tmp_path).compute_release())
    assert f"| #106 | {t(200)} | shipped |  |" in text


def test_cut_off_margin_per_srs(tmp_path: Path) -> None:
    result = world(tmp_path).compute_release()
    margins = {s.id: s.margin / H for b in result.brqs for s in b.srs if s.margin is not None}
    assert margins == {
        201: 100,  # merged at 400
        202: -20,  # merged at 450, its Bug verified at 520
        203: 200,
        204: 20,  # merged at 480 but not tagged: a margin all the same
        205: -90,
        206: 80,
        207: 150,
        208: 100,  # no code: its Task closed at 400
    }
    text = release.markdown(result)
    # Planned only: -90, -20, 20, 80, 100, 100, 200.
    assert "with a margin: 7; median 80.0 h; smallest -90.0 h; after the cut-off: 2." in text


def test_author_time_share_by_category(tmp_path: Path) -> None:
    result = world(tmp_path).compute_release()
    # coding runs from Active to the upload at merged_at - 5, clipped to [100, 500).
    assert result.author_hours == pytest.approx(
        {
            # 301: 200-395, 302: 200-445, 303: 200-295, 304: 200-475, 307: 200-345.
            # Bug 500 of SRS 202 (BRQ 101): Active 470 to Closed 520, no code, to 500.
            # Task 308 has no topic: Active 300 to Closed 400.
            "must_must": 195 + 245 + 95 + 275 + 145 + 30 + 100,
            "goal_aligned": 500 - 350,  # 305 (BRQ 103, goal 901): 350 to 585, clipped
            "critical_fix": 285 - 250,  # Bug 600 (601 is before planning)
            "other": (415 - 200) + (285 - 250),  # 306 (BRQ 104), Bug 602
        }
    )


def test_minor_release_load_counts_critical_fixes_tagged_in_the_period(tmp_path: Path) -> None:
    result = world(tmp_path).compute_release()
    assert result.minor == release.MinorLoad((600,), 1, ("R0.1",))
    text = release.markdown(result)
    assert "between the planning date and the release date: 1 work items (#600), 1 changes" in text


def test_unconfigured_inputs_report_their_metrics_unavailable(tmp_path: Path) -> None:
    config = {
        k: v
        for k, v in CONFIG.items()
        if k not in ("must_must_tag", "critical_fix_tag", "goal_link_type", "previous_line")
    }
    w = world(tmp_path)
    w.config = config
    result = w.compute_release()
    text = release.markdown(result)
    assert "Unavailable: the config has no `must_must_tag` and no `must_must_ids`." in text
    assert "Unavailable: the config has no `goal_link_type`." in text
    assert "Unavailable: the config has no `critical_fix_tag` and no `previous_line`." in text
    assert "| must_must | unavailable |  |" in text
    assert result.minor is None
    assert all(b.must_must == "" and b.goals == () for b in result.brqs)
    # The delivery metrics that need no tag still hold.
    assert "| All planned | 6 | 2 | 33% | 1 | 2 | 1 |" in text
    # With nothing to tell must-must and goal work apart, all of it is "other".
    hours = result.author_hours
    assert hours["must_must"] == hours["goal_aligned"] == hours["critical_fix"] == 0


def test_no_metric_adds_ranks(tmp_path: Path) -> None:
    """Changing rank values without changing their order changes no output."""
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    first = world(tmp_path / "a")
    second = world(tmp_path / "b")
    for spec in second.spec:
        for change in spec["history"].get("changes", []):
            if change["field"] == "rank" and change["value"]:
                change["value"] = change["value"] * 100 + 7
    a = first.compute_release()
    b = second.compute_release()
    assert release.markdown(a) == release.markdown(b)
    assert [x.position for x in a.brqs] == [x.position for x in b.brqs]


# --- smaller rules -----------------------------------------------------------------------


def ranked(values: list[float | None]) -> list[release.BrqResult]:
    brqs = [
        release.BrqResult(i, f"u{i}", release.PLANNED, release.SHIPPED, rank=v)
        for i, v in enumerate(values, start=1)
    ]
    release._rank(brqs, "lowest_first")
    return brqs


def test_ties_at_the_top_10_boundary_are_all_in() -> None:
    # Nine BRQs ranked 1..9, three tied at 10, one at 11.
    brqs = ranked([*range(1, 10), 10, 10, 10, 11])
    assert [b.position for b in brqs[9:]] == [10, 10, 10, 13]
    assert len(release.top(brqs, 10)) == 12
    # A tie that straddles the boundary: ranks 1..8, then three at 9 take positions 9.
    brqs = ranked([*range(1, 9), 9, 9, 9])
    assert len(release.top(brqs, 10)) == 11


def test_rank_order_can_be_reversed() -> None:
    brqs = [
        release.BrqResult(i, f"u{i}", release.PLANNED, release.SHIPPED, rank=v)
        for i, v in enumerate([1, 5, 3], start=1)
    ]
    release._rank(brqs, "highest_first")
    assert [b.position for b in brqs] == [3, 1, 2]


@pytest.mark.parametrize(
    ("states", "expected"),
    [
        (["in", "in"], "shipped"),
        (["in", "not_in"], "partial"),
        (["not_in", "not_in"], "missed"),
        (["in", "unknown"], "unknown"),  # could be shipped or partial
        (["not_in", "unknown"], "unknown"),  # could be missed or partial
        (["in", "not_in", "unknown"], "partial"),  # the unknown decides nothing
    ],
)
def test_brq_state_is_unknown_only_when_an_unknown_srs_would_decide(states, expected) -> None:
    assert release._brq_state(states) == expected


def test_cherry_pick_brings_its_task_to_the_line(tmp_path: Path) -> None:
    """A Task merged on trunk after the line branched, then picked onto the line."""
    w = ReleaseWorld(tmp_path)
    w.add_feature(101)
    w.add_req(201, 101)
    w.coded(301, 201, merged_at=520)
    w.topics[-1]["changes"][0]["change_id"] = "I1"
    w.row(301, status="untagged")  # trunk: the next major will ship it
    w.change(301, 3011, merged_at=540, branch="release/R1", change_id="I1")
    w.row(3011, branch="release/R1", line="R1", status="tagged", tag="R1.0", tag_at=t(650))
    [brq] = w.compute_release().brqs
    assert brq.state == "shipped"
    assert brq.srs[0].flags == ("picked",)
    assert brq.srs[0].last_merge == us(540)


def test_trunk_change_on_an_earlier_major_is_inherited(tmp_path: Path) -> None:
    w = ReleaseWorld(tmp_path)
    w.add_feature(101)
    w.add_req(201, 101)
    w.coded(301, 201, merged_at=60, active=40, created=30)
    w.tag(301, "R0", 80)  # shipped first in the previous major; R1 inherits it
    w.coded(302, 201, merged_at=300)
    w.tag(302, "R1", 650)
    [brq] = w.compute_release().brqs
    assert brq.state == "shipped"


def test_inherited_trunk_change_does_not_ship_before_the_line_is_tagged(
    tmp_path: Path,
) -> None:
    w = ReleaseWorld(tmp_path, as_of=600)
    w.add_feature(101)
    w.add_req(201, 101)
    w.coded(301, 201, merged_at=60, active=40, created=30)
    w.tag(301, "R0", 80)  # shipped in R0, but R1 has no tag yet
    result = w.compute_release()
    assert result.brqs[0].state == "missed" and not result.line_tagged


def test_trunk_change_first_tagged_on_a_later_major_is_not_inherited(tmp_path: Path) -> None:
    """Overlapping trains: R2's first tag comes before R1's release, but after R1's tag."""
    w = ReleaseWorld(tmp_path)
    w.add_feature(101)
    w.add_req(201, 101)
    w.coded(302, 201, merged_at=200)
    w.tag(302, "R1", 600)
    w.coded(301, 201, merged_at=300)  # merged after R1 branched
    w.row(301, line="R2", status="tagged", tag="R2.0-alpha", tag_at=t(650))
    [brq] = w.compute_release().brqs
    assert brq.state == "missed" and brq.srs[0].state == "not_in"


def test_inheritance_follows_release_order_not_tag_times(tmp_path: Path) -> None:
    """(a) A later major's tag before the line's own tag is still not inherited; (b) an
    earlier major tagged after the line's tag still is."""
    (tmp_path / "a").mkdir()
    a = ReleaseWorld(tmp_path / "a")
    a.add_feature(101)
    a.add_req(201, 101)
    a.coded(302, 201, merged_at=200)
    a.tag(302, "R1", 600)
    a.coded(301, 201, merged_at=300)
    a.row(301, line="R2", status="tagged", tag="R2.0-alpha", tag_at=t(550))
    assert a.compute_release().brqs[0].state == "missed"
    (tmp_path / "b").mkdir()
    b = ReleaseWorld(tmp_path / "b")
    b.add_feature(101)
    b.add_req(201, 101)
    b.coded(302, 201, merged_at=200)
    b.tag(302, "R1", 450)
    b.coded(301, 201, merged_at=60, active=40, created=30)
    b.tag(301, "R0", 650)  # R0's release tag came late
    assert b.compute_release().brqs[0].state == "shipped"


def test_trunk_change_on_an_unlisted_line_is_unknown(tmp_path: Path) -> None:
    w = ReleaseWorld(tmp_path)
    w.add_feature(101)
    w.add_req(201, 101)
    w.coded(302, 201, merged_at=200)
    w.tag(302, "R1", 600)
    w.coded(301, 201, merged_at=60, active=40, created=30)
    w.tag(301, "Q9", 80)
    [brq] = w.compute_release().brqs
    assert brq.state == "unknown"
    assert brq.srs[0].flags == ("unknown:line_not_in_config",)


def test_cherry_pick_covers_a_trunk_change_on_an_unlisted_line(tmp_path: Path) -> None:
    w = ReleaseWorld(tmp_path)
    w.add_feature(101)
    w.add_req(201, 101)
    w.coded(301, 201, merged_at=60, active=40, created=30)
    w.tag(301, "Q9", 80)
    w.topics[-1]["changes"][0]["change_id"] = "I1"
    w.change(301, 3011, merged_at=300, branch="release/R1", change_id="I1")
    w.row(3011, branch="release/R1", line="R1", status="tagged", tag="R1.0", tag_at=t(650))
    result = w.compute_release()
    assert result.brqs[0].srs[0].flags == ("picked",) and result.brqs[0].state == "shipped"
    assert "Lines in the containment table that `lines` doesn't list: Q9" in result.notes


def test_unknown_containment_never_reads_done_at_the_cut_off(tmp_path: Path) -> None:
    w = ReleaseWorld(tmp_path)
    w.add_feature(101)
    w.add_req(201, 101)
    w.coded(301, 201, merged_at=60, active=40, created=30, closed=70)
    w.tag(301, "R0", 80)
    w.coded(302, 201, merged_at=290, active=200, closed=300)
    w.row(302, status="unknown", reason="no_clone")
    w.add_feature(102)  # another BRQ gives R1 its release tag
    w.add_req(202, 102)
    w.coded(303, 202, merged_at=200)
    w.tag(303, "R1", 650)
    brq = by_id(w.compute_release())[101]
    assert brq.state == "unknown" and brq.stage_at_cutoff == "L7"


def test_stage_at_cut_off_keeps_a_later_major(tmp_path: Path) -> None:
    """The SRS's trunk change went to R2 and is in R2's tail: not done for this release."""
    w = ReleaseWorld(tmp_path)
    w.add_feature(101)
    w.add_req(201, 101)
    w.coded(301, 201, merged_at=290, active=200, closed=300)
    w.row(301, line="R2", status="tagged", tag="R2.0", tag_at=t(800))
    [brq] = w.compute_release().brqs
    assert brq.stage_at_cutoff == "L7"


def test_a_trunk_that_matches_no_row_is_noted(tmp_path: Path) -> None:
    w = ReleaseWorld(tmp_path)
    w.config["trunk"] = "main"  # the table says master
    w.add_feature(101)
    w.add_req(201, 101)
    w.coded(301, 201, merged_at=300)
    w.row(301, status="untagged")
    result = w.compute_release()
    assert any(
        "no change in the containment table is on the trunk branch main" in n for n in result.notes
    )


def test_no_code_srs_with_an_open_task_has_no_margin(tmp_path: Path) -> None:
    w = ReleaseWorld(tmp_path)
    w.add_feature(101)
    w.add_req(201, 101)
    w.add_task(task(301, 150, ("Active", 300)), (201,), topic=False)
    w.bug(500, 200, ("Closed", 250), srs_id=201)
    [srs_result] = w.compute_release().brqs[0].srs
    assert srs_result.state == "not_in" and srs_result.margin is None


def test_no_code_srs_margin_counts_its_last_task_close_not_a_merge(tmp_path: Path) -> None:
    w = ReleaseWorld(tmp_path)
    w.add_feature(101)
    w.add_req(201, 101)
    w.add_task(task(301, 150, ("Active", 300), ("Closed", 400)), (201,), topic=False)
    [srs_result] = w.compute_release().brqs[0].srs
    assert srs_result.last_merge is None and srs_result.margin == us(500) - us(400)


def test_stage_at_cut_off_ignores_a_backport_line(tmp_path: Path) -> None:
    """R1 is tagged before the cut-off, so the SRS is done there; its backport to R0 waits
    for a tag, which must not set the stage."""
    w = ReleaseWorld(tmp_path)
    w.add_feature(101)
    w.add_req(201, 101)
    w.coded(301, 201, merged_at=290, active=200, closed=300)
    w.tag(301, "R1", 450)
    w.change(301, 3011, merged_at=295, branch="release/R0")
    w.row(3011, branch="release/R0", line="R0", status="untagged")
    [brq] = w.compute_release().brqs
    assert brq.stage_at_cutoff == "done"


def test_cherry_pick_to_another_line_is_left_out(tmp_path: Path) -> None:
    w = ReleaseWorld(tmp_path)
    w.add_feature(101)
    w.add_req(201, 101)
    w.coded(301, 201, merged_at=300)
    w.tag(301, "R1", 650)
    w.topics[-1]["changes"][0]["change_id"] = "I1"
    w.change(301, 3011, merged_at=320, branch="release/R0", change_id="I1")
    w.row(3011, branch="release/R0", line="R0", status="untagged")
    [brq] = w.compute_release().brqs
    assert brq.state == "shipped" and brq.srs[0].flags == ("other_line",)


def test_untracked_only_and_missing_rows_are_unknown(tmp_path: Path) -> None:
    w = ReleaseWorld(tmp_path)
    w.add_feature(101)
    w.add_req(201, 101)
    w.coded(301, 201, merged_at=300, branch="feature/x")
    w.row(301, branch="feature/x", status="untracked")
    w.add_req(202, 101)
    w.coded(302, 201 + 1, merged_at=300)  # no row in the table
    [brq] = w.compute_release().brqs
    assert [(s.state, s.flags) for s in brq.srs] == [
        ("unknown", ("unknown:code_elsewhere", "unknown:untracked", "untracked_changes")),
        ("unknown", ("unknown:not_in_table",)),
    ]
    assert brq.state == "unknown"


def test_no_code_srs_with_a_task_open_at_the_cut_off_is_not_in(tmp_path: Path) -> None:
    w = ReleaseWorld(tmp_path)
    w.add_feature(101)
    w.add_req(201, 101)
    w.add_task(task(301, 150, ("Active", 300), ("Closed", 600)), (201,), topic=False)
    w.add_req(202, 101)  # no Task at all
    [brq] = w.compute_release().brqs
    assert [(s.state, s.flags) for s in brq.srs] == [
        ("not_in", ("no_code",)),
        ("not_in", ("no_code", "no_tasks")),
    ]
    assert brq.state == "missed"


def test_before_the_release_tag_nothing_has_shipped(tmp_path: Path) -> None:
    w = ReleaseWorld(tmp_path, as_of=600)
    w.add_feature(101)
    w.add_req(201, 101)
    w.coded(301, 201, merged_at=300)
    w.tag(301, "R1", 650)  # after as_of: did not exist yet
    result = w.compute_release()
    assert result.brqs[0].state == "missed"
    assert not result.line_tagged
    assert any("first tagged on line R1 by" in n for n in result.notes)


def test_as_of_before_planning_is_refused(tmp_path: Path) -> None:
    w = ReleaseWorld(tmp_path, as_of=50)
    w.add_feature(101)
    with pytest.raises(model.InputError, match="before the planning date"):
        w.compute_release()


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"schema": "other"}, "schema must be"),
        ({"version": 2}, "version must be 1"),
        ({"cutoff": t(800)}, "planning_date <= cutoff <= release_date"),
        ({"cutoff": "2026-03-02T00:00:00"}, "cutoff"),
        ({"rank_order": "up"}, "rank_order must be one of"),
        ({"critical_fix_field": "Custom.Critical"}, "critical_fix_field is not supported"),
        ({"must_must": "x"}, "unknown keys must_must"),
        ({"must_must_ids": [101]}, "must_must_tag or must_must_ids, not both"),
        ({"must_must_ids": []}, "must_must_ids must be a non-empty list"),
        ({"must_must_ids": ["101"]}, "must_must_ids must be a non-empty list"),
        ({"must_must_ids": [0]}, "must_must_ids must be a non-empty list"),
        ({"must_must_ids": "101"}, "must_must_ids must be a non-empty list"),
        ({"must_must_ids": [True]}, "must_must_ids must be a non-empty list"),
        ({"must_must_ids": [101, 101]}, "must_must_ids must be a non-empty list"),
        ({"line": ""}, "line must be a non-empty string"),
        ({"release_iteration_roots": []}, "release_iteration_roots must be"),
        ({"version": True}, "version must be 1"),
        ({"previous_line": "R1"}, "previous_line must be in lines, before line"),
        ({"previous_line": "R2"}, "previous_line must be in lines, before line"),
        ({"lines": ["R0", "R2"]}, "lines must list the majors"),
        ({"lines": ["R1", "R1"]}, "lines must list the majors"),
    ],
)
def test_bad_config_is_refused(tmp_path: Path, change: dict, message: str) -> None:
    path = tmp_path / "release.json"
    path.write_text(json.dumps({**CONFIG, **change}), encoding="utf-8")
    with pytest.raises(release.ConfigError, match=message):
        release.read_config(path)


def test_missing_trunk_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "release.json"
    path.write_text(json.dumps({k: v for k, v in CONFIG.items() if k != "trunk"}))
    with pytest.raises(release.ConfigError, match="trunk must be a non-empty string"):
        release.read_config(path)


# --- lost or changed evidence -------------------------------------------------------------


def link(at: float, rev: int, target: int, action: str = "added", rel: str = GOAL) -> dict:
    return {
        "rev": rev,
        "at": t(at),
        "field": "link",
        "action": action,
        "rel": rel,
        "target": target,
    }


def srs_204(tmp_path: Path, change) -> tuple[str, release.SrsResult, str]:
    """BRQ 102's state, its SRS 204 (missed the release) and the report after ``change``."""
    w = world(tmp_path)
    change(w)
    result = w.compute_release()
    brq = by_id(result)[102]
    return brq.state, next(s for s in brq.srs if s.id == 204), release.markdown(result)


def raw(w: ReleaseWorld, kind: str, ado_id: int) -> dict:
    return next(x for x in getattr(w, kind) if x["id"] == ado_id)


def lose_link_to_code(w: ReleaseWorld) -> None:
    raw(w, "topics", "topic-304")["wi_ids"] = []


def lose_task(w: ReleaseWorld) -> None:
    w.coded(3041, 204, merged_at=300)  # a sister Task that shipped
    w.tag(3041, "R1", 650)
    w.work.remove(raw(w, "work", 304))


def lose_link_to_srs(w: ReleaseWorld) -> None:
    w.coded(3041, 204, merged_at=300)
    w.tag(3041, "R1", 650)
    raw(w, "work", 304)["history"]["changes"] = [link(150, 1, 204, rel="Some.Link")]
    w.view_items = [i for i in w.view_items if i[1] != 304]


def lose_code_beside_a_sister(w: ReleaseWorld) -> None:
    w.coded(3041, 204, merged_at=300)
    w.tag(3041, "R1", 650)
    lose_link_to_code(w)


def pick_a_part(w: ReleaseWorld) -> None:
    raw(w, "topics", "topic-304")["changes"][0]["change_id"] = "I1"
    w.change(304, 3040, 490, branch="release/R1", change_id="I2")
    w.row(3040, branch="release/R1", line="R1", status="tagged", tag="R1.0", tag_at=t(650))


def sister(w: ReleaseWorld) -> None:
    """Another Task of SRS 204 that shipped, so that 204 looks shipped without 304."""
    w.coded(3041, 204, merged_at=300)
    w.tag(3041, "R1", 650)


def only_a_pick_to_another_line(w: ReleaseWorld) -> None:
    sister(w)
    raw(w, "topics", "topic-304")["changes"] = []
    w.change(304, 3040, 490, branch="release/R2")
    w.row(3040, branch="release/R2", line="R2", status="untagged")


def an_untracked_branch(w: ReleaseWorld) -> None:
    sister(w)
    next(r for r in w.rows if r["change"] == "304").update(status="untracked", branch="feature/x")


def a_merge_that_isnt_known(w: ReleaseWorld) -> None:
    w.change(304, 3040, 300)
    w.tag(3040, "R1", 650)
    raw(w, "topics", "topic-304")["changes"][0]["events"].pop()


def a_revert(w: ReleaseWorld) -> None:
    next(r for r in w.rows if r["change"] == "304").update(
        line="R1", status="tagged", tag="R1.0", tag_at=t(650)
    )
    w.coded(3042, 203, merged_at=490)
    w.tag(3042, "R1", 650)
    raw(w, "topics", "topic-3042")["changes"][0]["reverts"] = 304


def shipped_304(w: ReleaseWorld) -> None:
    raw(w, "topics", "topic-304")["changes"][0]["change_id"] = "I1"
    next(r for r in w.rows if r["change"] == "304").update(
        line="R1", status="tagged", tag="R1.0", tag_at=t(650)
    )


def reverting(w: ReleaseWorld, number: int, target: int, at: float, **row) -> None:
    """A revert outside any Task; ``row`` says where it is, on R1 when not given."""
    branch = row.pop("branch", TRUNK)
    end = {"at": t(at), "kind": "merged", "commit": f"{number:040x}"}
    change = {"number": number, "repo": "platform/os", "branch": branch, "reverts": target}
    change["events"] = [{"at": t(at - 5), "kind": "patchset", "patchset": 1}, end]
    w.topics.append({"id": f"r{number}", "name": f"r{number}", "wi_ids": [], "changes": [change]})
    w.row(number, branch, **(row or dict(line="R1", status="tagged", tag="R1.0", tag_at=t(650))))


def part_of_the_code_elsewhere(w: ReleaseWorld) -> None:
    shipped_304(w)
    w.change(304, 3040, 300)
    raw(w, "topics", "topic-304")["changes"][1]["repo"] = "platform/other"
    w.row(3040, status="untracked")


def three_reverts(w: ReleaseWorld) -> None:
    shipped_304(w)
    reverting(w, 3051, 304, 485)
    reverting(w, 3052, 3051, 490)
    reverting(w, 3053, 3052, 495)


def a_revert_on_the_line(w: ReleaseWorld) -> None:
    shipped_304(w)
    reverting(w, 3051, 304, 600, branch="release/R1")


def a_picked_revert(w: ReleaseWorld) -> None:
    """304 came by a cherry-pick; the revert names the trunk change."""
    raw(w, "topics", "topic-304")["changes"][0]["change_id"] = "I1"
    w.change(304, 3040, 490, branch="release/R1", change_id="I1")
    w.row(3040, "release/R1", line="R1", status="tagged", tag="R1.0", tag_at=t(650))
    reverting(w, 3051, 304, 600, branch="release/R1")


def a_revert_by_tasks_of_the_srs(w: ReleaseWorld) -> None:
    """The reverts themselves, and work in another repo, aren't the work landing again."""
    shipped_304(w)
    for number, target, at in ((3051, 304, 485), (3052, 3051, 490), (3053, 3052, 495)):
        w.coded(number, 204, merged_at=at)
        w.tag(number, "R1", 650)
        raw(w, "topics", f"topic-{number}")["changes"][0]["reverts"] = target
    w.coded(3054, 204, merged_at=497)
    w.tag(3054, "R1", 650)
    raw(w, "topics", "topic-3054")["changes"][0]["repo"] = "platform/other"


def work_that_is_a_revert(w: ReleaseWorld) -> None:
    """304 backs out somebody else's change, and is backed out itself."""
    shipped_304(w)
    raw(w, "topics", "topic-304")["changes"][0]["reverts"] = 3049
    reverting(w, 3051, 304, 485)


def a_revert_of_the_revert_without_a_row(w: ReleaseWorld) -> None:
    shipped_304(w)
    reverting(w, 3051, 304, 485)
    reverting(w, 3052, 3051, 490)
    w.rows.pop()


def a_revert_of_the_revert_that_cannot_be_placed(w: ReleaseWorld) -> None:
    shipped_304(w)
    reverting(w, 3051, 304, 485)
    reverting(w, 3052, 3051, 490, status="unknown", reason="no_clone")


def a_revert_undone_too_late(w: ReleaseWorld) -> None:
    shipped_304(w)
    reverting(w, 3051, 304, 485)
    reverting(w, 3052, 3051, 800, line="R1", status="tagged", tag="R1.1", tag_at=t(810))


def a_revert_outside_the_release(w: ReleaseWorld) -> None:
    shipped_304(w)
    reverting(w, 3051, 304, 680, status="untagged")


def a_revert_that_was_reverted(w: ReleaseWorld) -> None:
    shipped_304(w)
    reverting(w, 3051, 304, 485)
    reverting(w, 3052, 3051, 490)


def backports_to_an_older_line(w: ReleaseWorld) -> None:
    shipped_304(w)
    w.add_task(task(3060, 150, ("Active", 160), ("Closed", 500)), (204,))
    w.change(3060, 3061, 495, branch="release/R0", change_id="I1")
    w.row(3061, "release/R0", line="R0", status="tagged", tag="R0.1", tag_at=t(600))
    w.change(304, 3062, 300, branch="release/R0", change_id="I1")  # not merged yet
    raw(w, "topics", "topic-304")["changes"][-1]["events"].pop()


def a_reverted_revert_in_its_own_tasks(w: ReleaseWorld) -> None:
    shipped_304(w)
    for number, target, at in ((3051, 304, 485), (3052, 3051, 490)):
        w.coded(number, 204, merged_at=at)
        w.tag(number, "R1", 650)
        raw(w, "topics", f"topic-{number}")["changes"][0]["reverts"] = target


def links_made_after_the_cut_off(w: ReleaseWorld) -> None:
    shipped_304(w)
    extra = task(3064, 150, ("Active", 160))
    extra["history"]["changes"] = [link(550, 1, 204), link(800, 2, 204, "removed")]
    w.work.append(extra)
    raw(w, "spec", 204)["history"]["changes"] = [
        link(150, 1, 304, rel=release.CHILD),  # a child that the input has
        link(550, 2, 3065, rel=release.CHILD),
    ]


def a_change_after_the_release(w: ReleaseWorld) -> None:
    shipped_304(w)
    w.change(304, 3063, 800)
    raw(w, "topics", "topic-304")["changes"][-1]["events"].pop()


@pytest.mark.parametrize(
    "change",
    [
        a_revert_outside_the_release,
        a_revert_that_was_reverted,
        backports_to_an_older_line,
        a_change_after_the_release,
        a_reverted_revert_in_its_own_tasks,
        links_made_after_the_cut_off,
    ],
)
def test_normal_work_leaves_no_doubt(tmp_path: Path, change) -> None:
    state, found, _ = srs_204(tmp_path, change)
    assert (state, found.state, found.check) == ("shipped", "in", ())


def test_must_must_brqs_come_first_in_the_list_to_check(tmp_path: Path) -> None:
    w = world(tmp_path)
    lose_link_to_code(w)
    w.config["no_code_ids"] = [999]
    w.config["must_must_tag"] = "Other"
    raw(w, "spec", 108)["history"]["changes"].append(
        {"rev": 1, "at": t(6), "field": "tags", "added": ["Other"]}
    )
    rows = release._to_check(w.compute_release().planned)
    assert [row[0] for row in rows] == ["#108", "#102", "#104"]


def test_a_restored_change_is_open(tmp_path: Path) -> None:
    def change(w: ReleaseWorld) -> None:
        shipped_304(w)
        w.change(304, 3063, 300, merged=False)
        events = raw(w, "topics", "topic-304")["changes"][-1]["events"]
        events.append({"at": t(310), "kind": "restored"})

    assert srs_204(tmp_path, change)[1].check == ((304, "open_change"),)


def another_type_in_the_view(w: ReleaseWorld) -> None:
    sister(w)
    w.view_items = [(*i[:2], "Issue", i[3]) if i[1] == 304 else i for i in w.view_items]


def a_child_that_nobody_landed(w: ReleaseWorld) -> None:
    sister(w)
    w.work.remove(raw(w, "work", 304))
    w.view_items = [i for i in w.view_items if i[1] != 304]
    raw(w, "spec", 204)["history"]["changes"] = [link(150, 1, 304, rel=release.CHILD)]


def a_link_that_only_the_srs_had(w: ReleaseWorld) -> None:
    sister(w)
    w.view_items = [i for i in w.view_items if i[1] != 304]
    raw(w, "spec", 204)["history"]["changes"] = [
        link(150, 1, 304, rel="Some.Link"),
        link(550, 2, 304, "removed", rel="Some.Link"),  # after the cut-off
    ]


def a_pick_without_change_ids(w: ReleaseWorld) -> None:
    pick_a_part(w)
    for change in raw(w, "topics", "topic-304")["changes"]:
        change.pop("change_id")


def a_pick_in_another_repo(w: ReleaseWorld) -> None:
    pick_a_part(w)
    raw(w, "topics", "topic-304")["changes"][1].update(change_id="I1", repo="platform/other")


@pytest.mark.parametrize(
    ("change", "check", "text"),
    [
        (lose_link_to_code, (304, "no_code"), "| #304 | Closed, but no code is linked |"),
        (lose_code_beside_a_sister, (304, "no_code"), "| #304 | Closed, but no code"),
        (lose_task, (304, "task_not_in_input"), "| #304 | not in the input as a Task |"),
        (lose_link_to_srs, (304, "task_unlinked"), "| #304 | was linked to the SRS"),
        (only_a_pick_to_another_line, (304, "code_elsewhere"), "| #304 | has code on another"),
        (an_untracked_branch, (304, "code_elsewhere"), "| #304 | has code on another"),
        (part_of_the_code_elsewhere, (304, "code_elsewhere"), "| #304 | has code on another"),
        (three_reverts, (304, "reverted"), "| #304 | its change was reverted"),
        (a_revert_on_the_line, (304, "reverted"), "| #304 | its change was reverted"),
        (a_picked_revert, (304, "reverted"), "| #304 | its change was reverted"),
        (a_revert_by_tasks_of_the_srs, (304, "reverted"), "| #304 | its change was reverted"),
        (work_that_is_a_revert, (304, "reverted"), "| #304 | its change was reverted"),
        (a_revert_of_the_revert_without_a_row, (304, "reverted"), "| #304 | its change"),
        (a_revert_of_the_revert_that_cannot_be_placed, (304, "reverted"), "| #304 | its change"),
        (a_revert_undone_too_late, (304, "reverted"), "| #304 | its change was reverted"),
        (a_merge_that_isnt_known, (304, "open_change"), "| #304 | has a change that is neither"),
        (a_revert, (304, "reverted"), "| #304 | its change was reverted"),
        (another_type_in_the_view, (304, "task_not_in_input"), "| #304 | not in the input"),
        (a_child_that_nobody_landed, (304, "child_unknown"), "| #304 | a child of the SRS"),
        (a_link_that_only_the_srs_had, (304, "task_unlinked"), "| #304 | was linked to the SRS"),
        (a_pick_without_change_ids, (0, "pick_not_paired"), "|  | a trunk change missed the line"),
        (a_pick_in_another_repo, (0, "pick_not_paired"), "|  | a trunk change missed the line"),
        (pick_a_part, (0, "pick_not_paired"), "|  | a trunk change missed the line"),
    ],
)
def test_lost_evidence_never_ships_a_brq(tmp_path: Path, change, check, text) -> None:
    state, found, report = srs_204(tmp_path, change)
    assert (state, found.state, found.check) == ("unknown", "unknown", (check,))
    assert f"unknown:{check[1]}" in found.flags
    assert "| Must-must at planning | 2 | 1 | 50% | 0 | 0 | 1 |" in report
    assert f"| #102 | #204 {text}" in report


def test_work_that_landed_again_after_a_revert_or_was_abandoned_is_no_doubt(tmp_path) -> None:
    def change(w: ReleaseWorld) -> None:
        a_revert(w)
        w.change(304, 3043, 495)  # landed again
        w.tag(3043, "R1", 650)
        w.change(304, 3044, 300, merged=False)

    state, found, _ = srs_204(tmp_path, change)
    assert (state, found.state, found.check) == ("shipped", "in", ())


def test_a_link_removed_before_the_cut_off_is_a_plan_not_a_loss(tmp_path: Path) -> None:
    w = world(tmp_path)
    w.coded(3015, 203, merged_at=300)
    w.row(3015, status="untagged")
    changes = [link(150, 1, 201), link(400, 2, 201, "removed"), link(400, 2, 203)]
    raw(w, "work", 3015)["history"]["changes"] = changes
    dropped = task(3016, 150, ("Active", 160), title="[Decomposition] x")
    dropped["history"]["changes"] = [link(150, 1, 201), link(600, 2, 201, "removed")]
    w.work.append(dropped)
    assert by_id(w.compute_release())[101].state == "shipped"


def test_a_brq_that_the_input_cannot_show_is_not_forgotten(tmp_path: Path) -> None:
    w = world(tmp_path)
    raw(w, "spec", 102).pop("history")
    w.spec = [x for x in w.spec if x["id"] != 107]  # in the view, not in the input
    assert "**2 BRQs have no history" in release.markdown(w.compute_release())
    w.config = {k: v for k, v in w.config.items() if k != "must_must_tag"}
    w.config["must_must_ids"] = [101, 102]
    text = release.markdown(w.compute_release())
    assert "| Must-must at planning | 2 | 1 | 50% | 0 | 0 | 1 |" in text


def test_srs_without_a_brq_in_their_links_are_counted_also_when_one_is_gone(tmp_path) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    before, after = world(tmp_path / "a"), world(tmp_path / "b")
    after.view_spec = [row for row in after.view_spec if row[1] != 204]
    for w in (before, after):  # 201 to 208; 209 was created after the cut-off
        notes = w.compute_release().notes
        assert any("the input's links don't show: 8." in n for n in notes)


def test_a_late_addition_answers_for_its_srs_at_the_cut_off_only(tmp_path: Path) -> None:
    w = world(tmp_path)
    moves = [link(20, 1, 106), link(150, 2, 106, "removed"), link(150, 2, 102)]
    raw(w, "spec", 204)["history"]["changes"] = moves  # under 106 at planning, before it came in
    brqs = by_id(w.compute_release())
    assert [s.id for s in brqs[106].srs] == [207]
    assert brqs[106].state == "shipped" and brqs[102].state == "partial"


def test_nothing_ships_before_the_line_is_tagged_also_without_code(tmp_path: Path) -> None:
    w = world(tmp_path)
    w.as_of = 550
    w.rows = [r for r in w.rows if not (r["tag_at"] and r["tag_at"] > t(550))]
    result = w.compute_release()
    assert not result.line_tagged
    assert not [b.id for b in result.brqs if b.state == "shipped"]


def test_an_srs_without_tasks(tmp_path: Path) -> None:
    w = world(tmp_path)
    w.add_req(210, 101)
    assert by_id(w.compute_release())[101].state == "partial"
    w.config["no_code_ids"] = [308, 210]
    assert by_id(w.compute_release())[101].state == "shipped"


@pytest.mark.parametrize("listed_id", [304, 204])
def test_a_person_can_say_that_nothing_is_missing(tmp_path: Path, listed_id: int) -> None:
    def change(w: ReleaseWorld) -> None:
        lose_code_beside_a_sister(w)
        w.config["no_code_ids"] = [308, listed_id]

    state, found, report = srs_204(tmp_path, change)
    assert (state, found.state, found.check) == ("shipped", "in", ())
    assert "## To check by hand\n\n| BRQ" not in report


def test_an_open_task_leaves_a_shipped_srs_unknown(tmp_path: Path) -> None:
    w = world(tmp_path)
    w.add_task(task(3011, 150, ("Active", 300)), (201,), topic=False)
    w.add_task(task(3012, 600, ("Active", 610)), (202,), topic=False)  # after the cut-off
    w.add_task(task(3013, 150, title="[Decomposition] x"), (202,), topic=False)
    brq = by_id(w.compute_release())[101]
    assert [(s.id, s.state, s.check) for s in brq.srs] == [
        (201, "unknown", ((3011, "open_task"),)),
        (202, "in", ()),
    ]


def test_only_a_decomposition_task_ships_nothing(tmp_path: Path) -> None:
    w = ReleaseWorld(tmp_path)
    w.add_feature(101)
    w.add_req(201, 101)
    done = task(301, 150, ("Active", 160), ("Closed", 170), title="[Decomposition] x")
    w.add_task(done, (201,), topic=False)
    [found] = w.compute_release().brqs[0].srs
    assert (found.state, found.flags) == ("not_in", ("no_code", "no_tasks"))


@pytest.mark.parametrize("moved_at", [300, 550])
@pytest.mark.parametrize("still_in_view", [True, False])
def test_an_srs_that_left_its_brq_still_counts_for_it(
    tmp_path: Path, moved_at: float, still_in_view: bool
) -> None:
    w = world(tmp_path)
    # Under a User Story, whose own parent link is the one that moves.
    w.spec.append(
        {
            "id": 150,
            "type": "User Story",
            "history": {
                "created_at": t(0),
                "changes": [link(5, 1, 102), link(moved_at, 2, 102, "removed")],
            },
        }
    )
    raw(w, "spec", 204)["history"]["changes"] = [link(20, 1, 150)]
    w.view_spec = [
        (*row[:4], uid(107)) if row[1] == 204 else row
        for row in w.view_spec
        if still_in_view or row[1] != 204
    ]
    result = w.compute_release()
    brq = by_id(result)[102]
    found = {s.id: s for s in brq.srs}[204]
    assert "srs_moved" in found.flags
    assert (found.state, brq.state) == (
        ("not_in", "partial") if still_in_view else ("unknown", "unknown")
    )
    assert any("still counted for it: #204" in n for n in result.notes)


def test_a_check_by_hand_names_what_is_wrongly_shipped(tmp_path: Path) -> None:
    w = world(tmp_path)
    table = tmp_path / "hand.tsv"
    table.write_text(
        "brq_id\tstate\thow\n101\tpartial\tdemo\n102\tPartial\t\n103\tshipped\t\n104\tshipped\t\n106\tshipped\t\n",
        encoding="utf-8",
    )
    out = tmp_path / "r.md"
    args = [*cli_args(w), "--confirmed", str(table)]
    assert main([*args, "-o", str(out)]) == 0
    text = out.read_text(encoding="utf-8")
    assert (
        "checked: 5; same: 2; unknown here: 1; different: 2, of them wrongly shipped here: 1."
        in text
    )
    assert "| #101 | shipped | partial |\n| #103 | missed | shipped |" in text
    assert "**Don't use the shares above" in text
    assert main([*args, "-o", str(table), "--overwrite"]) == 2


@pytest.mark.parametrize(
    "text",
    [
        "",
        "brq_id,state\n1,shipped\n",
        "brq_id\tstate\n1\tyes\n",
        "brq_id\tstate\n",
        "brq_id\tstate\n1\tmissed\n1\tmissed\n",
    ],
)
def test_a_bad_check_by_hand_is_refused(tmp_path: Path, text: str) -> None:
    path = tmp_path / "hand.tsv"
    path.write_text(text, encoding="utf-8")
    with pytest.raises(model.InputError):
        release.read_confirmed(path)


# --- command line ------------------------------------------------------------------------


def cli_args(w: ReleaseWorld) -> list[str]:
    paths = w.write_all()
    cfg = w.tmp / "release.json"
    cfg.write_text(json.dumps(w.config), encoding="utf-8")
    return [
        "release",
        str(paths["input"]),
        "--view",
        str(paths["view"]),
        "--events",
        str(paths["events"]),
        "--containment",
        str(paths["table"]),
        "--config",
        str(cfg),
    ]


def test_cli_writes_report_and_both_tables_without_names(tmp_path: Path) -> None:
    w = world(tmp_path)
    for raw in w.work:
        raw["title"] = "Secret client title"
    args = cli_args(w)
    out, brqs, srs_out = tmp_path / "r.md", tmp_path / "b.csv", tmp_path / "s.csv"
    full = [*args, "-o", str(out), "--brqs", str(brqs), "--srs", str(srs_out)]
    assert main(full) == 0
    rows = list(csv.DictReader(io.StringIO(brqs.read_text(encoding="utf-8"))))
    assert [r["brq_id"] for r in rows] == ["101", "102", "103", "104", "105", "106", "108"]
    assert rows[2] == {
        "brq_id": "103",
        "brq_uid": uid(103),
        "set": "planned",
        "state": "missed",
        "srs_in_scope": "1",
        "srs_in": "0",
        "srs_not_in": "1",
        "srs_unknown": "0",
        "must_must": "",
        "goals": "901",
        "rank": "2",
        "position": "2",
        "spill_over": "yes",
        "stage_at_cutoff": "L5",
        "entered_utc": "",
        "flags": "",
    }
    srs_rows = list(csv.DictReader(io.StringIO(srs_out.read_text(encoding="utf-8"))))
    assert srs_rows[1]["srs_id"] == "202" and srs_rows[1]["margin_s"] == str(-20 * 3600)
    assert srs_rows[1]["last_verified_utc"] == t(520)
    for path in (out, brqs, srs_out):
        text = path.read_text(encoding="utf-8")
        assert "Secret" not in text and "Someone" not in text and "SRS-9" not in text
    assert main(full) == 2  # exists
    assert main([*full, "--overwrite"]) == 0


def test_cli_refuses_an_output_over_an_input(tmp_path: Path, capsys) -> None:
    w = world(tmp_path)
    args = cli_args(w)
    table = args[args.index("--containment") + 1]
    assert main([*args, "--brqs", table, "--overwrite"]) == 2
    assert "must not overwrite an input" in capsys.readouterr().err
    assert main([*args, "--brqs", str(tmp_path / "x"), "--srs", str(tmp_path / "x")]) == 2
    view = args[args.index("--view") + 1]
    assert main([*args, "--brqs", str(Path(view) / "spec_items.tsv"), "--overwrite"]) == 2


def test_cli_bad_config_exits_2(tmp_path: Path, capsys) -> None:
    w = world(tmp_path)
    w.config["rank_order"] = "sideways"
    assert main(cli_args(w)) == 2
    assert "rank_order" in capsys.readouterr().err
