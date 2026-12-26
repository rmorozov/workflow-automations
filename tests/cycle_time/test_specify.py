"""The specify stage split into drafting, review and gate time (CT-017).

Times are hours after BASE. Each scenario lists its events, so every span can be checked by
hand against docs/specs/cycle-time.md#span-rules ("Specify stage"). The SRS is a spec item
with no ADO states at all: it stays Proposed for the whole of L2, and only its spec topics
and gate events cut L2.
"""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from workflow_automations.cycle_time import events as stage_events
from workflow_automations.cycle_time import execution_view, model, specify, srs
from workflow_automations.cycle_time.cli import main

BASE = datetime(2026, 3, 2, tzinfo=UTC)
H = 3600 * model.SECOND
ROOT = "Platform\\Releases"
SRS = 200
BRQ = 100


def t(hours: float) -> str:
    return (BASE + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def us(hours: float) -> int:
    return model.parse_time(t(hours), "test")


def uid(n: int) -> str:
    return f"0190f000-0000-7000-8000-{n:012d}"


def ev(kind: str, at: float, **extra) -> dict:
    return {"kind": kind, "at": t(at), **extra}


def spec_topic(number: int, events: list[dict], *, by_uid: bool = False) -> dict:
    ref = {"uid": uid(SRS)} if by_uid else {"id": SRS}
    return {
        "id": f"topic-{number}",
        "name": f"spec-{number}",
        "wi_ids": [],
        "role": "spec",
        "srs": [ref],
        "changes": [{"number": number, "repo": "specs", "branch": "master", "events": events}],
    }


def two_rounds(number: int = 500, offset: float = 0) -> list[dict]:
    """Upload 40, −1 at 44, second patchset 48, +2 at 52, merged 55 (plus ``offset``)."""
    o = offset
    return [
        ev("patchset", 40 + o, patchset=1),
        ev("vote", 44 + o, patchset=1, value=-1, reviewer="r1"),
        ev("patchset", 48 + o, patchset=2),
        ev("vote", 52 + o, patchset=2, value=2, reviewer="r1"),
        ev("merged", 55 + o, patchset=2, commit="ab" * 20),
    ]


class World:
    """BRQ created 10 (origin 0), moved into a release iteration at 30: L2 starts at 30."""

    def __init__(self, tmp: Path, as_of: float = 1000) -> None:
        self.tmp = tmp
        self.as_of = as_of
        self.topics: list[dict] = []
        self.events: list[dict] = []
        self.no_release_move = False

    def event(self, kind: str, at: float, source: str = "observed", **evidence) -> None:
        self.events.append(
            {"uid": uid(SRS), "kind": kind, "at": t(at), "at_source": source, "evidence": evidence}
        )

    def ready(self, at: float, source: str = "commit") -> None:
        self.event("readiness_passed", at, source, template="srs", commit="cd" * 20)

    def hold(self, start: float, end: float | None, kind: str = "gate_cleared") -> None:
        digests = {"policy_version": "1", "fields_sha256": "a" * 64, "inputs_sha256": "b" * 64}
        self.event("gate_queued", start, **digests)
        if end is not None:
            extra = {"decision": "open"} if kind == "gate_decided" else {}
            self.event(kind, end, **digests, **extra)

    def write(self) -> dict[str, Path]:
        brq = {
            "id": BRQ,
            "type": "Feature",
            "origin_at": t(0),
            "history": {
                "created_at": t(10),
                "changes": []
                if self.no_release_move
                else [{"rev": 2, "at": t(30), "field": "iteration", "value": ROOT}],
            },
        }
        spec = {"id": SRS, "type": "Requirement", "history": {"created_at": t(35)}}
        inp = self.tmp / "input.json"
        inp.write_text(
            json.dumps(
                {
                    "schema": model.SCHEMA,
                    "version": 1,
                    "as_of": t(self.as_of),
                    "work_items": [],
                    "spec_items": [brq, spec],
                    "topics": self.topics,
                }
            ),
            encoding="utf-8",
        )
        view = self.tmp / "view"
        view.mkdir(exist_ok=True)
        cols = ["uid", "ado_id", "number", "type", "parent_uid", "feature_uid", "area", "tier"]
        rows = [
            [uid(BRQ), str(BRQ), "BRQ-1", "Feature", "", "", "A", "open"],
            [uid(SRS), str(SRS), "SRS-9", "Requirement", uid(BRQ), uid(BRQ), "A", "open"],
        ]
        text = "\n".join("\t".join(r) for r in [cols, *rows]) + "\n"
        (view / "spec_items.tsv").write_text(text, encoding="utf-8")
        (view / "view.tsv").write_text(
            "\t".join(sorted(execution_view.VIEW_COLUMNS)) + "\n", encoding="utf-8"
        )
        (view / "by_srs.tsv").write_text(
            "\t".join(sorted(execution_view.BY_SRS_COLUMNS)) + "\n", encoding="utf-8"
        )
        (view / "manifest.json").write_text(json.dumps({"collection": "c"}), encoding="utf-8")
        events = self.tmp / "events.jsonl"
        header = {"schema": stage_events.SCHEMA, "version": 1}
        events.write_text(
            "".join(json.dumps(x) + "\n" for x in [header, *self.events]), encoding="utf-8"
        )
        config = self.tmp / "config.json"
        config.write_text(
            json.dumps(
                {"schema": srs.CONFIG_SCHEMA, "version": 1, "release_iteration_roots": [ROOT]}
            ),
            encoding="utf-8",
        )
        return {"input": inp, "view": view, "events": events, "config": config}

    def compute(self) -> srs.SrsStages:
        paths = self.write()
        [result] = srs.compute_stages(
            model.read(paths["input"]),
            execution_view.read(paths["view"]),
            stage_events.read(paths["events"]),
            srs.read_config(paths["config"]),
        ).srs
        return result


def spans(result: srs.SrsStages) -> list[tuple[str, int, float, float, tuple[str, ...]]]:
    """(kind, round, start hour, end hour, flags), and the split must add up to L2."""
    split = result.specify
    assert split is not None
    l2 = result.stage("L2")
    assert l2 is not None and (split.start, split.end) == (l2.start, l2.end)
    assert sum(s.duration for s in split.spans) == l2.duration
    return [
        (s.kind, s.round, (s.start - us(0)) / H, (s.end - us(0)) / H, s.flags) for s in split.spans
    ]


def test_two_review_rounds_and_a_gate_hold_add_up_to_l2(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.topics.append(spec_topic(500, two_rounds()))
    world.hold(50, 53)  # overlaps review (48-52) and submit wait (52-55)
    world.ready(58)
    result = world.compute()
    assert spans(result) == [
        ("drafting", 1, 30, 40, ()),
        ("review_wait", 1, 40, 44, ()),
        ("drafting", 2, 44, 48, ()),
        ("review_wait", 2, 48, 50, ()),
        ("gate_hold", 2, 50, 53, ("approximate", "cleared")),
        ("submit_wait", 2, 53, 55, ()),
        ("drafting", 2, 55, 58, ()),  # waiting for readiness after the merge: no new round
    ]
    assert result.specify.topics == ("topic-500",)
    assert result.specify.flags == ()


def test_approval_to_submit_is_submit_wait_not_unattributed(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.topics.append(spec_topic(500, two_rounds()))
    world.ready(58)
    kinds = {(k, a, b) for k, _, a, b, _ in spans(world.compute())}
    assert ("submit_wait", 52, 55) in kinds
    assert not any(k == "unattributed" for k, _, _ in kinds)


def test_a_hold_that_a_decision_ends_ends_there_and_commit_times_are_exact(
    tmp_path: Path,
) -> None:
    world = World(tmp_path)
    world.event("gate_queued", 36, "commit")
    world.event("gate_decided", 38, "commit", decision="open")
    world.ready(50)
    assert spans(world.compute()) == [
        ("drafting", 1, 30, 36, ()),
        ("gate_hold", 1, 36, 38, ()),
        ("drafting", 1, 38, 50, ()),  # no spec change was reworked: same round
    ]


def test_repeated_queue_continues_a_hold_and_an_unended_hold_stops_at_readiness(
    tmp_path: Path,
) -> None:
    world = World(tmp_path)
    world.hold(40, None)
    world.hold(42, None)  # new digests while still held
    world.ready(45)
    world.event("gate_cleared", 47)  # after readiness: outside L2
    assert spans(world.compute()) == [
        ("drafting", 1, 30, 40, ()),
        ("gate_hold", 1, 40, 45, ("approximate",)),
    ]


def test_a_hold_from_before_l2_is_clipped_and_its_clipped_start_is_exact(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.event("gate_queued", 25, "observed")
    world.event("gate_cleared", 33, "commit")
    world.event("gate_decided", 34, "observed", decision="open")  # ends no hold
    world.ready(40)
    assert spans(world.compute()) == [
        ("gate_hold", 1, 30, 33, ("cleared",)),
        ("drafting", 1, 33, 40, ()),
    ]


def test_overlapping_review_and_gate_is_counted_once(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.topics.append(spec_topic(500, two_rounds()))
    world.hold(39, 56)  # covers both review rounds
    world.ready(58)
    assert spans(world.compute()) == [
        ("drafting", 1, 30, 39, ()),
        ("gate_hold", 1, 39, 56, ("approximate", "cleared")),
        ("drafting", 1, 56, 58, ()),
    ]


def test_spec_change_after_readiness_adds_nothing(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.topics.append(spec_topic(500, two_rounds()))
    world.topics.append(spec_topic(501, two_rounds(offset=30)))  # uploaded at 70
    world.ready(58)
    result = world.compute()
    assert result.stage("L2").duration == 28 * H
    assert result.specify.topics == ("topic-500",)
    assert [k for k, *_ in spans(result)] == [
        "drafting",
        "review_wait",
        "drafting",
        "review_wait",
        "submit_wait",
        "drafting",
    ]


def test_change_open_at_readiness_counts_only_up_to_readiness(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.topics.append(spec_topic(500, two_rounds()))  # merged at 55
    world.ready(54)
    assert spans(world.compute())[-1] == ("submit_wait", 2, 52, 54, ())


def test_a_clear_at_readiness_still_ends_and_flags_its_hold(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.hold(40, 50)  # one backlog-sync run stamps the clear and readiness alike
    world.ready(50, source="observed")
    result = world.compute()
    assert spans(result)[-1] == ("gate_hold", 1, 40, 50, ("approximate", "cleared"))
    assert result.specify.flags == ("approximate_end",)


def test_back_to_back_holds_stay_two_spans(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.hold(40, 45, kind="gate_decided")
    world.hold(45, 47)
    world.ready(50)
    assert spans(world.compute())[1:3] == [
        ("gate_hold", 1, 40, 45, ("approximate",)),
        ("gate_hold", 1, 45, 47, ("approximate", "cleared")),
    ]


def test_a_missing_l1_merged_into_l2_is_flagged_on_the_split(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.no_release_move = True
    world.ready(58)
    result = world.compute()
    assert result.stage("L2").flags == ("merged:L1",)
    assert result.specify.flags == ("merged:L1",)
    assert spans(result) == [("drafting", 1, 10, 58, ())]


def test_change_naming_the_srs_only_by_spec_item_counts(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.topics.append(spec_topic(500, two_rounds(), by_uid=True))
    world.ready(58)
    result = world.compute()
    assert result.specify.topics == ("topic-500",)
    assert ("review_wait", 1, 40, 44, ()) in spans(result)


def test_code_topics_and_other_srs_do_not_count(tmp_path: Path) -> None:
    world = World(tmp_path)
    other = spec_topic(502, two_rounds())
    other["srs"] = [{"id": 999}]
    world.topics.append(other)
    world.ready(58)
    assert spans(world.compute()) == [("drafting", 1, 30, 58, ())]


def test_two_spec_topics_review_wins_over_submit_wait(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.topics.append(spec_topic(500, two_rounds()))
    world.topics.append(spec_topic(501, two_rounds(offset=5)))  # review 53-57 vs 500's submit
    world.ready(65)
    rows = spans(world.compute())
    assert ("review_wait", 2, 53, 57, ()) in rows
    assert ("submit_wait", 2, 57, 60, ()) in rows


def test_observed_readiness_flags_the_split_and_open_l2_ends_at_as_of(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.ready(50, source="observed")
    assert world.compute().specify.flags == ("approximate_end",)

    world = World(tmp_path, as_of=45)
    world.topics.append(spec_topic(500, two_rounds()))
    result = world.compute()
    assert result.stage("L2").status == "open"
    assert result.specify.flags == ("open",)
    assert spans(result)[-1] == ("drafting", 2, 44, 45, ())


def test_no_split_when_l2_is_missing(tmp_path: Path) -> None:
    world = World(tmp_path, as_of=20)  # starts at origin 0; still in L1
    assert world.compute().specify is None


def test_validate_refuses_a_gap() -> None:
    bad = specify.SpecifySplit(0, 10, (specify.SpecSpan("drafting", 1, 0, 5),))
    with pytest.raises(specify.SpecifyError):
        specify.validate(bad)


def test_cli_writes_specify_rows_that_add_up_to_l2(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.topics.append(spec_topic(500, two_rounds()))
    world.hold(50, 53)
    world.ready(58)
    paths = world.write()
    out, split = tmp_path / "stages.csv", tmp_path / "specify.csv"
    args = ["srs", str(paths["input"]), "--view", str(paths["view"]), "--events",
            str(paths["events"]), "--config", str(paths["config"]), "-o", str(out),
            "--specify", str(split)]  # fmt: skip
    assert main(args) == 0
    stages = list(csv.DictReader(io.StringIO(out.read_text(encoding="utf-8"))))
    l2 = next(r for r in stages if r["stage"] == "L2")
    rows = list(csv.DictReader(io.StringIO(split.read_text(encoding="utf-8"))))
    assert list(rows[0]) == srs.SPECIFY_COLUMNS
    assert sum(int(r["duration_s"]) for r in rows) == int(l2["duration_s"])
    assert [r["kind"] for r in rows][3:5] == ["review_wait", "gate_hold"]
    assert rows[4]["flags"] == "approximate;cleared"
    assert all(r["srs_id"] == str(SRS) and r["team"] == srs.NO_TEAM for r in rows)
    same = ["srs", str(paths["input"]), "--view", str(paths["view"]), "--events",
            str(paths["events"]), "--config", str(paths["config"]), "--summary", str(split),
            "--specify", str(split), "--overwrite"]  # fmt: skip
    assert main(same) == 2
