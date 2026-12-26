"""SRS lead time stages L0 to L5 (CT-015), on hand-derived synthetic scenarios.

Times are hours after BASE. Every scenario states its milestones, so each expected
duration can be checked by hand against docs/specs/value-stream.md#stages.
"""

from __future__ import annotations

import csv
import io
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from workflow_automations.cycle_time import events as stage_events
from workflow_automations.cycle_time import execution_view, model, srs
from workflow_automations.cycle_time.cli import main

BASE = datetime(2026, 3, 2, tzinfo=UTC)
H = 3600 * model.SECOND
ROOT = "Platform\\Releases"
CONFIG = {
    "schema": srs.CONFIG_SCHEMA,
    "version": 1,
    "release_iteration_roots": [ROOT],
}


def t(hours: float) -> str:
    return (BASE + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def us(hours: float) -> int:
    return model.parse_time(t(hours), "test")


def uid(n: int) -> str:
    return f"0190f000-0000-7000-8000-{n:012d}"


def brq(ado_id: int, created: float, origin: float | None = None, moves=()) -> dict:
    changes = [
        {"rev": i + 2, "at": t(at), "field": "iteration", "value": path}
        for i, (at, path) in enumerate(moves)
    ]
    item = {
        "id": ado_id,
        "type": "Feature",
        "history": {"created_at": t(created), "changes": changes},
    }
    if origin is not None:
        item["origin_at"] = t(origin)
        item["origin_kind"] = "email"
    return item


def req(ado_id: int, created: float) -> dict:
    return {"id": ado_id, "type": "Requirement", "history": {"created_at": t(created)}}


def task(ado_id: int, created: float, *states: tuple[str, float], title="Implement", team="Team A"):
    entries = [{"rev": 1, "state": "Proposed", "at": t(created)}]
    entries += [{"rev": i + 2, "state": s, "at": t(at)} for i, (s, at) in enumerate(states)]
    return {
        "id": ado_id,
        "type": "Task",
        "team": team,
        "title": title,
        "states": entries,
        "history": {"created_at": t(created)},
    }


def code_topic(wi_id: int) -> dict:
    """A topic that only makes the Task an implementation Task."""
    return {"id": f"topic-{wi_id}", "name": f"wi-{wi_id}", "wi_ids": [wi_id], "changes": []}


class World:
    """One scenario: an input file, an execution view, an events file and a config."""

    def __init__(self, tmp: Path, as_of: float = 1000) -> None:
        self.tmp = tmp
        self.as_of = as_of
        self.spec: list[dict] = []
        self.work: list[dict] = []
        self.topics: list[dict] = []
        self.view_spec: list[tuple] = []  # (uid, ado_id, type, parent_uid, feature_uid)
        self.view_items: list[tuple] = []  # (uid, ado_id, type, srs uids)
        self.events: list[dict] = []

    def add_brq(self, ado_id: int, created: float, origin=None, moves=()) -> str:
        self.spec.append(brq(ado_id, created, origin, moves))
        self.view_spec.append((uid(ado_id), ado_id, "Feature", "", ""))
        return uid(ado_id)

    def add_srs(self, ado_id: int, created: float, brq_id: int | None, in_input=True) -> str:
        if in_input:
            self.spec.append(req(ado_id, created))
        parent = uid(brq_id) if brq_id else ""
        self.view_spec.append((uid(ado_id), ado_id, "Requirement", parent, parent))
        return uid(ado_id)

    def add_task(self, raw: dict, srs_ids: tuple[int, ...], topic: bool = True) -> None:
        self.work.append(raw)
        if topic:
            self.topics.append(code_topic(raw["id"]))
        srs_uids = ",".join(uid(s) for s in srs_ids)
        self.view_items.append((uid(raw["id"]), raw["id"], raw["type"], srs_uids))

    def ready(self, srs_id: int, at: float, kind: str = "readiness_passed") -> None:
        self.events.append(
            {
                "uid": uid(srs_id),
                "kind": kind,
                "at": t(at),
                "at_source": "commit",
                "evidence": {"template": "srs", "tree": "open", "commit": "ab" * 20},
            }
        )

    def write(self, version: int = 1) -> dict[str, Path]:
        inp = self.tmp / "input.json"
        inp.write_text(
            json.dumps(
                {
                    "schema": model.SCHEMA,
                    "version": 1,
                    "as_of": t(self.as_of),
                    "work_items": self.work,
                    "spec_items": self.spec,
                    "topics": self.topics,
                }
            ),
            encoding="utf-8",
        )
        view = self.tmp / "view"
        view.mkdir(exist_ok=True)
        spec_cols = ["uid", "ado_id", "number", "type", "parent_uid", "feature_uid", "area", "tier"]
        lines = ["\t".join(spec_cols)]
        for u, ado_id, kind, parent, feature in self.view_spec:
            lines.append("\t".join([u, str(ado_id), "SRS-9", kind, parent, feature, "A", "open"]))
        (view / "spec_items.tsv").write_text("\n".join(lines) + "\n", encoding="utf-8")
        cols = sorted(execution_view.VIEW_COLUMNS)
        lines = ["\t".join(cols)]
        for u, ado_id, kind, srs_uids in self.view_items:
            row = dict.fromkeys(cols, "")
            row.update(uid=u, ado_id=str(ado_id), type=kind, srs=srs_uids, tier="open")
            row["assignee"] = "Someone Secret"
            lines.append("\t".join(row[c] for c in cols))
        (view / "view.tsv").write_text("\n".join(lines) + "\n", encoding="utf-8")
        by_srs = "\t".join(sorted(execution_view.BY_SRS_COLUMNS)) + "\n"
        (view / "by_srs.tsv").write_text(by_srs, encoding="utf-8")
        (view / "manifest.json").write_text(json.dumps({"collection": "c"}), encoding="utf-8")
        ev = self.tmp / "events.jsonl"
        header = {"schema": stage_events.SCHEMA, "version": version}
        ev.write_text(
            "".join(json.dumps(x) + "\n" for x in [header, *self.events]), encoding="utf-8"
        )
        cfg = self.tmp / "config.json"
        cfg.write_text(json.dumps(CONFIG), encoding="utf-8")
        return {"input": inp, "view": view, "events": ev, "config": cfg}

    def compute(self) -> srs.Computed:
        paths = self.write()
        return srs.compute_stages(
            model.read(paths["input"]),
            execution_view.read(paths["view"]),
            stage_events.read(paths["events"]),
            srs.read_config(paths["config"]),
        )


def table(result: srs.SrsStages) -> dict[str, tuple[str, float | None, tuple[str, ...]]]:
    """Stage -> (status, hours, flags)."""
    return {
        s.stage: (s.status, None if s.duration is None else s.duration / H, s.flags)
        for s in result.stages
    }


def assert_partition(result: srs.SrsStages, end_hours: float) -> None:
    total = sum(s.duration for s in result.stages if s.duration is not None)
    assert total == us(end_hours) - result.start
    cursor = result.start
    for s in result.stages:
        if s.start is None:
            continue
        assert s.start == cursor
        cursor = s.end


def complete(world: World, srs_id: int = 200, brq_id: int = 100) -> None:
    """Origin 0, BRQ 10, release move 30, SRS 35, ready 50, decomposition closed 60,
    implementation Task created 61, Active 70, Closed 100."""
    world.add_brq(brq_id, 10, origin=0, moves=[(20, "Platform\\Backlog"), (30, ROOT + "\\R1")])
    world.add_srs(srs_id, 35, brq_id)
    world.ready(srs_id, 50)
    world.add_task(
        task(300, 52, ("Active", 55), ("Closed", 60), title="[Decomposition] split"),
        (srs_id,),
        topic=False,
    )
    world.add_task(task(301, 61, ("Active", 70), ("Closed", 100)), (srs_id,))


def test_complete_srs_stages_add_up(tmp_path: Path) -> None:
    world = World(tmp_path)
    complete(world)
    [result] = world.compute().srs
    assert table(result) == {
        "L0": ("done", 10, ()),
        "L1": ("done", 20, ()),
        "L2": ("done", 20, ()),
        "L3": ("done", 10, ()),
        "L4": ("done", 10, ()),
        "L5": ("done", 30, ()),
    }
    assert result.team == "Team A" and result.critical_task == 301
    assert_partition(result, 100)


def test_no_origin_date_starts_at_brq_creation(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.add_brq(100, 10, moves=[(30, ROOT)])
    world.add_srs(200, 35, 100)
    world.ready(200, 50)
    world.add_task(task(301, 61, ("Active", 70), ("Closed", 100)), (200,))
    [result] = world.compute().srs
    assert result.start == us(10)
    rows = table(result)
    assert rows["L0"] == ("unavailable", None, ())
    assert rows["L1"] == ("done", 20, ())
    assert rows["L3"] == ("done", 11, ())  # no decomposition Task: first Task created at 61
    assert_partition(result, 100)


def test_ready_without_task_is_open_in_l3(tmp_path: Path) -> None:
    world = World(tmp_path, as_of=80)
    world.add_brq(100, 10, origin=0, moves=[(30, ROOT)])
    world.add_srs(200, 35, 100)
    world.ready(200, 50)
    [result] = world.compute().srs
    rows = table(result)
    assert list(rows) == ["L0", "L1", "L2", "L3"]
    assert rows["L3"] == ("open", 30, ("open",))
    assert result.team == srs.NO_TEAM and result.critical_task is None
    assert_partition(result, 80)


def test_never_ready_merges_l2_into_l3(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.add_brq(100, 10, origin=0, moves=[(30, ROOT)])
    world.add_srs(200, 35, 100)
    world.add_task(task(301, 61, ("Active", 70), ("Closed", 100)), (200,))
    [result] = world.compute().srs
    rows = table(result)
    assert rows["L2"] == ("missing", None, ("missing",))
    assert rows["L3"] == ("done", 31, ("merged:L2",))  # 30 -> 61
    assert_partition(result, 100)


def test_first_readiness_counts_and_loss_is_flagged(tmp_path: Path) -> None:
    world = World(tmp_path)
    complete(world)
    world.ready(200, 75, "readiness_lost")
    world.ready(200, 80)
    [result] = world.compute().srs
    assert table(result)["L2"] == ("done", 20, ("readiness_lost",))
    assert_partition(result, 100)


def test_task_active_before_ready_is_out_of_order(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.add_brq(100, 10, origin=0, moves=[(30, ROOT)])
    world.add_srs(200, 35, 100)
    world.ready(200, 50)
    world.add_task(task(301, 40, ("Active", 45), ("Closed", 100)), (200,))
    [result] = world.compute().srs
    rows = table(result)
    assert rows["L3"] == ("done", 0, ("out_of_order",))
    assert rows["L4"] == ("done", 0, ("out_of_order",))
    assert rows["L5"] == ("done", 50, ())
    assert_partition(result, 100)


def test_later_closing_task_is_critical(tmp_path: Path) -> None:
    world = World(tmp_path)
    complete(world)
    world.add_task(
        task(302, 62, ("Active", 65), ("Closed", 120), team="Team B"), (200,)
    )  # starts first, closes last
    [result] = world.compute().srs
    rows = table(result)
    assert rows["L4"] == ("done", 5, ())  # first Active at 65
    assert rows["L5"] == ("done", 55, ())  # 65 -> 120
    assert result.critical_task == 302 and result.team == "Team B"
    assert_partition(result, 120)


def test_task_still_proposed_without_topic_keeps_l5_open(tmp_path: Path) -> None:
    world = World(tmp_path, as_of=200)
    complete(world)
    world.add_task(task(303, 90), (200,), topic=False)  # unclassified: still counts
    [result] = world.compute().srs
    rows = table(result)
    assert rows["L5"] == ("open", 130, ("open",))  # 70 -> as_of 200
    assert result.critical_task == 303
    assert_partition(result, 200)


def test_srs_without_brq_starts_at_its_creation(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.add_srs(200, 35, None)
    world.ready(200, 50)
    world.add_task(task(301, 61, ("Active", 70), ("Closed", 100)), (200,))
    [result] = world.compute().srs
    rows = table(result)
    assert rows["L0"][0] == rows["L1"][0] == "unavailable"
    assert rows["L2"] == ("done", 15, ())
    assert result.brq_id is None and "no_brq" in result.flags
    assert_partition(result, 100)


def test_srs_without_brq_and_nothing_else_is_open_in_l2(tmp_path: Path) -> None:
    world = World(tmp_path, as_of=40)
    world.add_srs(200, 35, None)
    [result] = world.compute().srs
    rows = table(result)
    assert list(rows) == ["L0", "L1", "L2"]
    assert rows["L2"] == ("open", 5, ("open",))


def test_two_srs_of_one_brq_count_l0_and_l1_once(tmp_path: Path) -> None:
    world = World(tmp_path)
    complete(world)
    world.add_srs(201, 36, 100)
    world.ready(201, 51)
    world.add_task(task(310, 62, ("Active", 71), ("Closed", 110), team="Team B"), (201,))
    computed = world.compute()
    assert [s.srs_id for s in computed.srs] == [200, 201]
    rows = srs.summary(computed, min_cell=1)
    l0 = [r for r in rows if r["stage"] == "L0"]
    l1 = [r for r in rows if r["stage"] == "L1"]
    # Counted once, under the team of the BRQ's last SRS (201 closes at 110).
    assert [(r["team"], r["count"]) for r in l0] == [("Team B", 1)]
    assert [(r["team"], r["count"]) for r in l1] == [("Team B", 1)]
    l2 = {r["team"]: r["count"] for r in rows if r["stage"] == "L2"}
    assert l2 == {"Team A": 1, "Team B": 1}
    text = srs.stages_csv(computed)
    shared = [r for r in csv.DictReader(io.StringIO(text)) if r["stage"] in ("L0", "L1")]
    assert len(shared) == 4 and all("brq_shared" in r["flags"] for r in shared)


def test_cell_below_minimum_size_is_withheld(tmp_path: Path) -> None:
    world = World(tmp_path)
    for i in range(5):
        complete_like = 200 + i
        world.add_srs(complete_like, 35, None)
        world.ready(complete_like, 50 + i)
        world.add_task(task(400 + i, 61, ("Active", 70), ("Closed", 100)), (complete_like,))
    world.add_srs(299, 35, None)
    world.ready(299, 50)
    world.add_task(task(499, 61, ("Active", 70), ("Closed", 90), team="Team B"), (299,))
    rows = {(r["team"], r["stage"]): r for r in srs.summary(world.compute())}
    a = rows[("Team A", "L2")]
    assert a["count"] == 5 and a["withheld"] == "" and a["p50_h"] == 17.0
    b = rows[("Team B", "L2")]
    assert b["count"] == b["p50_h"] == b["p95_h"] == "" and b["withheld"] == "yes"
    assert b["work_items"] == 1 and b["unlinked"] == 0


def test_unlinked_share_beside_every_row(tmp_path: Path) -> None:
    world = World(tmp_path)
    complete(world)
    world.work.append(task(900, 10, ("Active", 20)))  # in the input, not in the view
    rows = srs.summary(world.compute(), min_cell=1)
    assert rows and all(r["unlinked"] == 1 and r["work_items"] == 3 for r in rows)
    assert rows[0]["unlinked_share"] == "33%"


def test_events_file_with_unknown_version_is_refused(tmp_path: Path) -> None:
    world = World(tmp_path)
    complete(world)
    paths = world.write(version=2)
    with pytest.raises(stage_events.EventsError, match="version must be 1"):
        stage_events.read(paths["events"])
    code = main(
        ["srs", str(paths["input"]), "--view", str(paths["view"]), "--events",
         str(paths["events"]), "--config", str(paths["config"])]
    )  # fmt: skip
    assert code == 2


def test_events_other_schema_and_bad_lines_are_refused(tmp_path: Path) -> None:
    path = tmp_path / "e.jsonl"
    path.write_text('{"schema": "other", "version": 1}\n', encoding="utf-8")
    with pytest.raises(stage_events.EventsError, match="not a"):
        stage_events.read(path)
    header = json.dumps({"schema": stage_events.SCHEMA, "version": 1})
    path.write_text(header + '\n{"uid": "u", "kind": "readiness_passed", "at": "x"}\n')
    with pytest.raises(stage_events.EventsError, match=":2: at_source"):
        stage_events.read(path)
    unknown = {"uid": "u", "kind": "future_kind", "at": "x"}
    path.write_text(header + "\n" + json.dumps(unknown) + "\n")
    assert stage_events.read(path).skipped == 1


def test_milestones_after_as_of_have_not_happened(tmp_path: Path) -> None:
    world = World(tmp_path, as_of=90)
    complete(world)  # the implementation Task closes at 100, after as_of
    [result] = world.compute().srs
    assert table(result)["L5"] == ("open", 20, ("open",))
    assert_partition(result, 90)


def test_config_paths_ignore_case_and_slashes(tmp_path: Path) -> None:
    path = tmp_path / "c.json"
    path.write_text(json.dumps({**CONFIG, "release_iteration_roots": ["platform/releases"]}))
    config = srs.read_config(path)
    assert config.is_release("Platform\\Releases\\R1")
    assert config.is_release("PLATFORM\\RELEASES")
    assert not config.is_release("Platform\\ReleasesOld")
    path.write_text(json.dumps({**CONFIG, "release_iteration_roots": []}))
    with pytest.raises(srs.ConfigError):
        srs.read_config(path)


def test_cli_writes_stages_and_summary_without_names(tmp_path: Path, capsys) -> None:
    world = World(tmp_path)
    complete(world)
    paths = world.write()
    out, summary = tmp_path / "stages.csv", tmp_path / "summary.csv"
    args = ["srs", str(paths["input"]), "--view", str(paths["view"]), "--events",
            str(paths["events"]), "--config", str(paths["config"]), "-o", str(out),
            "--summary", str(summary), "--min-cell", "1"]  # fmt: skip
    assert main(args) == 0
    stages = list(csv.DictReader(io.StringIO(out.read_text())))
    assert [r["stage"] for r in stages] == list(srs.STAGES)
    assert stages[0]["start_utc"] == t(0) and stages[-1]["end_utc"] == t(100)
    lead = [r for r in csv.DictReader(io.StringIO(summary.read_text())) if r["stage"] == "lead"]
    assert lead[0]["p50_h"] == "100.0"
    for text in (out.read_text(), summary.read_text()):
        assert "Someone Secret" not in text and "SRS-9" not in text and "split" not in text
    assert main(args) == 2  # outputs exist and --overwrite was not given
    assert "exists" in capsys.readouterr().err
    assert main([*args, "--overwrite"]) == 0


def test_summary_no_team_row_and_lead_only_for_done_l5(tmp_path: Path) -> None:
    world = World(tmp_path, as_of=200)
    complete(world)
    world.add_srs(201, 36, None)  # no Task: no team, never reaches L5
    world.ready(201, 40)
    rows = srs.summary(world.compute(), min_cell=1)
    teams = {(r["team"], r["stage"]): r["count"] for r in rows}
    assert teams[(srs.NO_TEAM, "L2")] == 1
    assert (srs.NO_TEAM, "lead") not in teams and teams[("Team A", "lead")] == 1
    assert rows[-1]["team"] == srs.NO_TEAM  # sorted last


def test_brq_missing_from_view_or_input_is_flagged(tmp_path: Path) -> None:
    world = World(tmp_path)
    world.view_spec.append((uid(100), 100, "Feature", "", ""))  # BRQ with no history
    world.add_srs(200, 35, 100)
    world.add_srs(201, 35, 999)  # BRQ uid not in the view
    computed = world.compute()
    flags = {s.srs_id: s.flags for s in computed.srs}
    assert flags == {200: ("brq_history_missing",), 201: ("brq_not_in_view",)}
    assert all(table(s)["L0"][0] == "unavailable" for s in computed.srs)


def test_config_and_header_versions_are_strict(tmp_path: Path) -> None:
    path = tmp_path / "c.json"
    path.write_text(json.dumps({**CONFIG, "version": 2}))
    with pytest.raises(srs.ConfigError, match="version"):
        srs.read_config(path)
    path.write_text(json.dumps({**CONFIG, "schema": "other"}))
    with pytest.raises(srs.ConfigError, match="schema"):
        srs.read_config(path)
    ev = tmp_path / "e.jsonl"
    ev.write_text(json.dumps({"schema": stage_events.SCHEMA, "version": True}) + "\n")
    with pytest.raises(stage_events.EventsError, match="version"):
        stage_events.read(ev)


def test_cli_refuses_one_file_for_both_outputs(tmp_path: Path) -> None:
    world = World(tmp_path)
    complete(world)
    paths = world.write()
    same = tmp_path / "out.csv"
    args = ["srs", str(paths["input"]), "--view", str(paths["view"]), "--events",
            str(paths["events"]), "--config", str(paths["config"]), "-o", str(same),
            "--summary", str(same), "--overwrite"]  # fmt: skip
    assert main(args) == 2 and not same.exists()
