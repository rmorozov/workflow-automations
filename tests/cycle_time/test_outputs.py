"""Input validation, the partition check, trace nesting, percentiles and the CLI."""

import csv
import json
import time
from collections import defaultdict
from pathlib import Path

import pytest

from workflow_automations.cycle_time import model, perfetto, report
from workflow_automations.cycle_time.cli import main
from workflow_automations.cycle_time.spans import PartitionError, Result, Span, compute, validate

SCENARIOS = sorted((Path(__file__).parent / "scenarios").glob("*.json"))


def all_results():
    return compute(model.merge([model.read(p) for p in SCENARIOS]))


def minimal(**over):
    data = {
        "schema": model.SCHEMA,
        "version": 1,
        "as_of": "2026-11-06T00:00:00Z",
        "work_items": [
            {"id": 1, "states": [{"rev": 1, "state": "Active", "at": "2026-11-02T09:00:00Z"}]}
        ],
        "topics": [],
    }
    data.update(over)
    return data


@pytest.mark.parametrize(
    "change, message",
    [
        ({"schema": "other"}, "schema"),
        ({"version": 2}, "version"),
        ({"as_of": "2026-11-06T00:00:00"}, "time zone"),
        (
            {
                "work_items": [
                    {"id": 1, "states": [{"rev": 1, "state": "Done", "at": "2026-11-02T09:00Z"}]}
                ]
            },
            "state",
        ),
        ({"work_items": [{"id": 1, "states": []}]}, "at least one"),
        (
            {
                "work_items": [
                    {
                        "id": True,
                        "states": [{"rev": 1, "state": "Active", "at": "2026-11-02T09:00Z"}],
                    }
                ]
            },
            "integer",
        ),
        (
            {"work_items": [{"id": 1, "states": [None]}]},
            r"work_items\[0\]\.states\[0\]: must be an object",
        ),
        ({"work_items": "x"}, "must be a list"),
        ({"topics": [{"id": "t", "changes": [None]}]}, r"changes\[0\]: must be an object"),
        ({"topics": [{"id": "t", "changes": [{"number": 1, "events": [5]}]}]}, r"events\[0\]"),
        ({"topics": [{"id": "t", "builds": "x"}]}, r"topics\[0\]\.builds: must be a list"),
        ({"topics": [None]}, r"topics\[0\]: must be an object"),
    ],
)
def test_invalid_input_is_refused(change, message):
    with pytest.raises(model.InputError, match=message):
        model.load(minimal(**change))


def test_build_times_must_be_ordered():
    topic = {
        "id": "t",
        "wi_ids": [1],
        "builds": [
            {
                "id": 1,
                "queued_at": "2026-11-02T10:00Z",
                "started_at": "2026-11-02T09:00Z",
                "finished_at": None,
                "result": None,
            }
        ],
    }
    with pytest.raises(model.InputError, match="queued_at <= started_at"):
        model.load(minimal(topics=[topic]))


def test_states_follow_revision_order_not_timestamps():
    # Two ADO changes in the same second: rev decides that Resolved came last.
    wi = {
        "id": 1,
        "states": [
            {"rev": 2, "state": "Resolved", "at": "2026-11-02T10:00Z"},
            {"rev": 1, "state": "Active", "at": "2026-11-02T10:00Z"},
        ],
    }
    data = model.load(minimal(work_items=[wi]))
    assert [s.state for s in data.work_items[1].states] == ["Active", "Resolved"]


def test_unknown_work_item_link_is_a_warning():
    data = model.load(minimal(topics=[{"id": "t", "wi_ids": [99]}]))
    assert "99" in data.warnings[0]


def test_partition_check_rejects_gaps():
    item = model.load(minimal()).work_items[1]
    result = Result(
        item,
        cycle_start=0,
        cycle_end=100,
        spans=[Span("coding", 1, 0, 40), Span("gate", 1, 50, 100)],
    )
    with pytest.raises(PartitionError):
        validate(result)


def test_merge_refuses_colliding_ids():
    part = model.read(SCENARIOS[0])
    with pytest.raises(model.InputError, match="more than one input"):
        model.merge([part, model.read(SCENARIOS[0])])


@pytest.mark.parametrize("mode", perfetto.MODES)
def test_trace_slices_nest_strictly_per_lane(mode):
    trace = perfetto.export(all_results(), mode)
    lanes = defaultdict(list)
    for event in trace["traceEvents"]:
        if event["ph"] == "X":
            assert event["dur"] >= 0
            if mode == "aligned":
                assert event["ts"] >= 0
            lanes[(event["pid"], event["tid"])].append((event["ts"], event["ts"] + event["dur"]))
    for slices in lanes.values():
        stack = []
        for start, end in sorted(slices, key=lambda s: (s[0], -s[1])):
            while stack and stack[-1] <= start:
                stack.pop()
            assert not stack or end <= stack[-1], "partial overlap on one lane"
            stack.append(end)


def test_trace_has_one_cycle_per_started_item_and_spans_at_depth_two():
    trace = perfetto.export(all_results())
    cycles = [e for e in trace["traceEvents"] if e.get("cat") == "cycle"]
    expected = sum(len(json.loads(p.read_text())["expected"]) for p in SCENARIOS)
    assert len(cycles) == expected
    names = {e["name"] for e in trace["traceEvents"] if e.get("cat") == "span"}
    assert {"coding", "rework", "review_wait", "ci_run", "unattributed"} <= names


def test_percentile_interpolates_linearly():
    assert report.percentile([1, 2, 3, 4], 0.5) == 2.5
    assert report.percentile([10], 0.95) == 10
    assert report.percentile([0, 10], 0.95) == pytest.approx(9.5)


def test_summary_leaves_out_open_cycles():
    rows = report.summary(all_results())
    tools_cycles = [r for r in rows if r["team"] == "Tools" and r["kind"] == "cycle"]
    # 107, 108, 110, 113, 114, 122, 123, 126, 133; 109 and 115 are open
    assert sum(r["work_items"] for r in tools_cycles) == 9


def test_cli_refuses_to_overwrite(tmp_path, capsys):
    out = tmp_path / "trace.json"
    assert main(["trace", str(SCENARIOS[0]), "-o", str(out)]) == 0
    assert json.loads(out.read_text())["otherData"]["mode"] == "calendar"
    assert main(["trace", str(SCENARIOS[0]), "-o", str(out)]) == 2
    assert "--overwrite" in capsys.readouterr().err
    assert (
        main(["trace", str(SCENARIOS[0]), "-o", str(out), "--overwrite", "--mode", "aligned"]) == 0
    )


def test_cli_spans_csv(capsys):
    assert main(["spans", str(SCENARIOS[2])]) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[0].startswith("wi_id,team")
    assert any("rework,2" in line and "inferred_patchset" in line for line in lines)


def test_cli_reports_bad_input(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text("{}")
    assert main(["report", str(bad)]) == 2
    assert "schema" in capsys.readouterr().err


def scenario(stem):
    return next(p for p in SCENARIOS if p.stem.startswith(stem))


def test_overlapping_builds_get_separate_lanes_and_run_to_the_cutoff():
    results = compute(model.read(scenario("15_")))
    trace = perfetto.export(results)
    lanes = {
        e["tid"]: e["args"]["name"] for e in trace["traceEvents"] if e["name"] == "thread_name"
    }
    ci = [e for e in trace["traceEvents"] if e.get("cat") == "ci"]
    by_build = defaultdict(list)
    for e in ci:
        by_build[e["args"]["build"]].append(e)
    assert lanes[by_build[11501][0]["tid"]] != lanes[by_build[11502][0]["tid"]]
    cutoff_us = model.parse_time("2026-11-02T13:00:00Z", "") * perfetto.US
    running = next(e for e in by_build[11502] if e["name"].startswith("build"))
    assert running["name"] == "build 11502 running" and running["args"]["ongoing"]
    assert running["ts"] + running["dur"] == cutoff_us
    (queued,) = by_build[11503]
    assert queued["name"] == "queued" and queued["args"]["ongoing"]
    assert queued["ts"] + queued["dur"] == cutoff_us


def test_each_file_keeps_its_own_cutoff():
    open_monday = model.read(scenario("09_"))  # as_of 2026-11-02T18:00Z
    later = model.read(scenario("01_"))  # as_of 2026-11-06
    (alone,) = [r for r in compute(open_monday) if r.item.id == 109]
    merged = next(r for r in compute(model.merge([open_monday, later])) if r.item.id == 109)
    assert merged.cycle_end == alone.cycle_end == model.parse_time("2026-11-02T18:00Z", "")
    assert merged.spans == alone.spans


def test_critical_topic_ignores_activity_after_close():
    data = model.load(
        minimal(
            work_items=[
                {
                    "id": 1,
                    "states": [
                        {"rev": 1, "state": "Active", "at": "2026-11-02T09:00Z"},
                        {"rev": 2, "state": "Closed", "at": "2026-11-02T12:00Z"},
                    ],
                }
            ],
            topics=[
                {
                    "id": "merged",
                    "wi_ids": [1],
                    "changes": [
                        {
                            "number": 1,
                            "events": [
                                {"kind": "patchset", "patchset": 1, "at": "2026-11-02T09:30Z"},
                                {"kind": "merged", "at": "2026-11-02T11:00Z"},
                            ],
                        }
                    ],
                },
                {
                    "id": "late",
                    "wi_ids": [1],
                    "changes": [
                        {
                            "number": 2,
                            "events": [
                                {"kind": "patchset", "patchset": 1, "at": "2026-11-02T09:40Z"}
                            ],
                        }
                    ],
                    "builds": [
                        {
                            "id": 9,
                            "queued_at": "2026-11-02T11:30Z",
                            "started_at": "2026-11-02T12:30Z",
                            "finished_at": "2026-11-02T13:00Z",
                            "result": "pass",
                        }
                    ],
                },
            ],
        )
    )
    (result,) = compute(data)
    assert result.critical_topic == "merged"


def test_report_csv_quotes_team_names(tmp_path):
    raw = json.loads(scenario("01_").read_text())
    raw["work_items"][0]["team"] = "Platform, Core"
    path = tmp_path / "in.json"
    path.write_text(json.dumps(raw))
    out = tmp_path / "report.csv"
    assert main(["report", str(path), "--csv", "-o", str(out)]) == 0
    rows = list(csv.reader(out.read_text().splitlines()))
    assert all(len(row) == 6 for row in rows)
    assert rows[1][0] == "Platform, Core"


def test_cli_leaves_neighbouring_files_alone(tmp_path):
    out = tmp_path / "report.csv"
    neighbour = tmp_path / "report.csv.tmp"
    neighbour.write_text("keep me")
    assert main(["report", str(SCENARIOS[0]), "--csv", "-o", str(out)]) == 0
    assert neighbour.read_text() == "keep me"
    assert sorted(p.name for p in tmp_path.iterdir()) == ["report.csv", "report.csv.tmp"]


def test_tested_must_map_changes_to_patchsets():
    topic = {
        "id": "t",
        "wi_ids": [1],
        "builds": [{"id": 1, "queued_at": "2026-11-02T10:00Z", "tested": {"abc": 1}}],
    }
    with pytest.raises(model.InputError, match="change number"):
        model.load(minimal(topics=[topic]))


def test_cli_exits_2_on_malformed_nested_records(tmp_path, capsys):
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps(minimal(work_items=[{"id": 1, "states": [None]}])))
    assert main(["spans", str(bad)]) == 2
    assert "states[0]" in capsys.readouterr().err


def test_shared_topic_is_flagged_from_any_linked_topic():
    raw = json.loads(scenario("06_").read_text())
    raw["work_items"].append(
        {"id": 999, "states": [{"rev": 1, "state": "Active", "at": "2026-11-02T09:00Z"}]}
    )
    raw["topics"][0]["wi_ids"] = [106, 999]  # the non-critical topic is shared
    results = {r.item.id: r for r in compute(model.load(raw))}
    assert results[106].critical_topic == "t106b"
    assert {"multi_topic", "shared_topic"} <= results[106].flags


def test_early_build_queue_counts_as_activity_before_active():
    raw = json.loads(scenario("01_").read_text())
    raw["topics"][0]["builds"][0]["queued_at"] = "2026-11-02T06:00:00Z"
    (result,) = compute(model.load(raw))
    assert "activity_before_active" in result.flags
    assert result.metrics["activity_before_active_s"] == 3 * 3600


def test_aligned_trace_clips_ci_phases_at_the_cycle_start():
    raw = json.loads(scenario("01_").read_text())
    # Active at 10:25 on day two: between the 10:20 queue and the 10:30 build start.
    raw["work_items"][0]["states"][1]["at"] = "2026-11-03T10:25:00Z"
    raw["work_items"][0]["states"][2]["at"] = "2026-11-03T10:25:00Z"
    results = compute(model.load(raw))
    kinds = [s.kind for s in results[0].spans]
    assert "ci_queue" in kinds and "ci_run" in kinds
    ci = [e for e in perfetto.export(results, "aligned")["traceEvents"] if e.get("cat") == "ci"]
    queued = next(e for e in ci if e["name"] == "queued")
    assert (
        queued["ts"] == 0 and queued["dur"] == 5 * 60 * model.SECOND and queued["args"]["clipped"]
    )
    assert any(e["name"] == "build 10101 pass" for e in ci)


def test_many_builds_compute_in_linear_time():
    # Sequential builds used to be rescanned at every cut (quadratic): 400 took 0.26 s.
    base = model.parse_time("2026-11-02T10:00:00Z", "")
    builds = []
    for k in range(3000):
        q = base + k * 600 * model.SECOND
        builds.append(
            {
                "id": k,
                "queued_at": model.format_time(q),
                "started_at": model.format_time(q + 60 * model.SECOND),
                "finished_at": model.format_time(q + 300 * model.SECOND),
                "result": "pass" if k % 2 else "infra",
            }
        )
    data = model.load(
        minimal(
            topics=[
                {
                    "id": "t",
                    "wi_ids": [1],
                    "changes": [
                        {
                            "number": 1,
                            "events": [
                                {"kind": "patchset", "patchset": 1, "at": "2026-11-02T09:10Z"},
                                {"kind": "ready", "at": "2026-11-02T09:30Z"},
                                {"kind": "vote", "value": 2, "at": "2026-11-02T09:40Z"},
                            ],
                        }
                    ],
                    "builds": builds,
                }
            ],
            as_of="2026-11-30T00:00:00Z",
        )
    )
    started = time.perf_counter()
    (result,) = compute(data)
    assert time.perf_counter() - started < 3.0
    assert sum(s.kind == "ci_run" for s in result.spans) == 3000


def test_critical_topic_prefers_a_completed_topic_over_a_partly_merged_one():
    def change(number, *events):
        return {"number": number, "events": [dict(e) for e in events]}

    ps = {"kind": "patchset", "patchset": 1}
    data = model.load(
        minimal(
            work_items=[
                {
                    "id": 1,
                    "states": [
                        {"rev": 1, "state": "Active", "at": "2026-11-02T00:00Z"},
                        {"rev": 2, "state": "Closed", "at": "2026-11-02T01:00Z"},
                    ],
                }
            ],
            topics=[
                {
                    "id": "done",
                    "wi_ids": [1],
                    "changes": [
                        change(
                            1,
                            {**ps, "at": "2026-11-02T00:05Z"},
                            {"kind": "merged", "at": "2026-11-02T00:15Z"},
                        )
                    ],
                },
                {
                    "id": "half",
                    "wi_ids": [1],
                    "changes": [
                        change(
                            2,
                            {**ps, "at": "2026-11-02T00:06Z"},
                            {"kind": "merged", "at": "2026-11-02T00:20Z"},
                        ),
                        change(
                            3,
                            {**ps, "at": "2026-11-02T00:07Z"},
                            {"kind": "ready", "at": "2026-11-02T00:25Z"},
                        ),
                    ],
                },
            ],
        )
    )
    (result,) = compute(data)
    assert result.critical_topic == "done"


def test_stale_builds_compute_in_linear_time():
    # Builds of an outdated patchset are retired, not kept and rescanned at every cut.
    base = model.parse_time("2026-11-02T10:00:00Z", "")
    builds = []
    for k in range(3000):
        q = base + k * 600 * model.SECOND
        builds.append(
            {
                "id": k,
                "queued_at": model.format_time(q),
                "started_at": model.format_time(q + 60 * model.SECOND),
                "finished_at": model.format_time(q + 300 * model.SECOND),
                "result": "pass",
                "tested": {"1": 1},
            }
        )
    data = model.load(
        minimal(
            topics=[
                {
                    "id": "t",
                    "wi_ids": [1],
                    "changes": [
                        {
                            "number": 1,
                            "events": [
                                {"kind": "patchset", "patchset": 1, "at": "2026-11-02T09:10Z"},
                                {"kind": "patchset", "patchset": 2, "at": "2026-11-02T09:20Z"},
                                {"kind": "ready", "at": "2026-11-02T09:30Z"},
                                {"kind": "vote", "value": 2, "at": "2026-11-02T09:40Z"},
                            ],
                        }
                    ],
                    "builds": builds,
                }
            ],
            as_of="2026-11-30T00:00:00Z",
        )
    )
    started = time.perf_counter()
    (result,) = compute(data)
    assert time.perf_counter() - started < 3.0
    assert {s.kind for s in result.spans} == {"coding", "review_wait", "unattributed"}


def test_repeated_partial_builds_compute_in_linear_time():
    # A1+B1 pending, every build tests A1 only: none is current, and repeats of the same
    # tested map keep one entry instead of a growing history scanned at every cut.
    base = model.parse_time("2026-11-02T10:00:00Z", "")
    builds = []
    for k in range(3000):
        q = base + k * 600 * model.SECOND
        builds.append(
            {
                "id": k,
                "queued_at": model.format_time(q),
                "started_at": model.format_time(q + 60 * model.SECOND),
                "finished_at": model.format_time(q + 300 * model.SECOND),
                "result": "pass",
                "tested": {"1": 1},
            }
        )
    events = [
        {"kind": "patchset", "patchset": 1, "at": "2026-11-02T09:10Z"},
        {"kind": "ready", "at": "2026-11-02T09:30Z"},
        {"kind": "vote", "value": 2, "at": "2026-11-02T09:40Z"},
    ]
    data = model.load(
        minimal(
            topics=[
                {
                    "id": "t",
                    "wi_ids": [1],
                    "changes": [{"number": 1, "events": events}, {"number": 2, "events": events}],
                    "builds": builds,
                }
            ],
            as_of="2026-11-30T00:00:00Z",
        )
    )
    started = time.perf_counter()
    (result,) = compute(data)
    assert time.perf_counter() - started < 3.0
    assert {s.kind for s in result.spans} == {"coding", "review_wait", "unattributed"}


def test_critical_topic_ranks_by_completion_transition():
    # A became complete at 00:20 (abandon of its open sibling), B at 00:12: A is critical,
    # although A's last merge (00:07) is earlier than B's.
    def change(number, *events):
        return {"number": number, "events": [dict(e) for e in events]}

    ps = {"kind": "patchset", "patchset": 1}
    data = model.load(
        minimal(
            work_items=[
                {
                    "id": 1,
                    "states": [
                        {"rev": 1, "state": "Active", "at": "2026-11-02T00:00Z"},
                        {"rev": 2, "state": "Closed", "at": "2026-11-02T00:30Z"},
                    ],
                }
            ],
            topics=[
                {
                    "id": "A",
                    "wi_ids": [1],
                    "changes": [
                        change(
                            1,
                            {**ps, "at": "2026-11-02T00:01Z"},
                            {"kind": "merged", "at": "2026-11-02T00:07Z"},
                        ),
                        change(
                            2,
                            {**ps, "at": "2026-11-02T00:03Z"},
                            {"kind": "abandoned", "at": "2026-11-02T00:20Z"},
                        ),
                    ],
                },
                {
                    "id": "B",
                    "wi_ids": [1],
                    "changes": [
                        change(
                            3,
                            {**ps, "at": "2026-11-02T00:02Z"},
                            {"kind": "merged", "at": "2026-11-02T00:12Z"},
                        )
                    ],
                },
            ],
        )
    )
    (result,) = compute(data)
    assert result.critical_topic == "A"


def test_spans_csv_keeps_sub_second_times():
    out = report.spans_csv(compute(model.read(scenario("20_"))))
    assert "2026-11-02T10:04:00.100000Z" in out and ",0.8," in out


def _label_item(b_events, branch="main", labels=None):
    rules = labels or {
        "mandatory": ["Build"],
        "extra": [{"repo": "r", "branch": "release/*", "labels": ["Lint"]}],
    }
    return model.load(
        minimal(
            labels=rules,
            topics=[
                {
                    "id": "t",
                    "wi_ids": [1],
                    "changes": [{"number": 1, "repo": "r", "branch": branch, "events": b_events}],
                }
            ],
        )
    )


def _vote(at, value, label="Code-Review", **kw):
    return {"kind": "vote", "at": f"2026-11-02T{at}Z", "value": value, "label": label, **kw}


def _ps(at, n, **kw):
    return {"kind": "patchset", "at": f"2026-11-02T{at}Z", "patchset": n, **kw}


def test_label_rules_add_extras_by_repo_and_branch_pattern():
    rules = model.LabelRules(("Build",), (("r", "release/*", ("Lint",)),))
    assert rules.required("r", "release/2") == {"Build", "Lint"}
    assert rules.required("r", "main") == {"Build"}
    assert rules.required("other", "release/2") == {"Build"}


def test_labels_of_an_earlier_patchset_do_not_count():
    events = [
        _ps("09:10", 1),
        _vote("09:20", 2),
        _vote("09:30", 1, "Build", patchset=1),
        _ps("09:40", 2, keeps_votes=True),
        _vote("09:50", 1, "Build", patchset=1),  # late vote for the old patchset
    ]
    (result,) = compute(_label_item(events))
    assert [s.kind for s in result.spans][-2:] == ["submit_wait", "unattributed"]
    assert result.spans[-1].start == model.parse_time("2026-11-02T09:40Z", "")


def test_extra_label_counts_only_on_matching_branches():
    events = [
        _ps("09:10", 1),
        _vote("09:20", 2),
        _vote("09:30", 1, "Build", patchset=1),
        _vote("09:30", -1, "Lint", patchset=1),
    ]
    (main,) = compute(_label_item(events, "main"))
    assert main.spans[-1].kind == "submit_wait"  # Lint is not required on main
    (release,) = compute(_label_item(events, "release/1"))
    assert release.spans[-1].kind == "ci_failed"  # required there, and nothing answered it


def test_files_with_and_without_label_rules_combine():
    merged = model.merge([model.read(scenario("01_")), model.read(scenario("25_"))])
    kinds = {r.item.id: {s.kind for s in r.spans} for r in compute(merged)}
    assert "ci_retry" in kinds[131] and "submit_wait" in kinds[101]


@pytest.mark.parametrize(
    "labels, message",
    [
        ({"mandatory": "Build"}, "labels.mandatory"),
        ({"mandatory": ["Build"], "extra": [{"repo": "r", "labels": ["L"]}]}, "branch"),
        (
            {"mandatory": ["Build"], "extra": [{"repo": "r", "branch": "*", "labels": [1]}]},
            "labels",
        ),
    ],
)
def test_bad_label_rules_are_refused(labels, message):
    with pytest.raises(model.InputError, match=message):
        model.load(minimal(labels=labels))


def test_code_review_votes_count_only_on_their_patchset():
    late_approval = [
        _ps("09:10", 1),
        _ps("09:20", 2),
        _vote("09:30", 1, "Build", patchset=2),
        _vote("09:40", 2, patchset=1),  # late +2 for the old patchset
    ]
    (result,) = compute(_label_item(late_approval))
    assert result.spans[-1].kind == "review_wait"
    late_withdrawal = [
        _ps("09:10", 1),
        _vote("09:15", 2, reviewer="r1"),
        _ps("09:20", 2, keeps_votes=True),
        _vote("09:30", 1, "Build", patchset=2),
        _vote("09:40", 0, reviewer="r1", patchset=1),  # withdrawal on the old patchset
    ]
    (result,) = compute(_label_item(late_withdrawal))
    assert result.spans[-1].kind == "submit_wait"


def test_events_after_the_close_leave_a_closed_item_alone():
    def data(extra):
        events = [
            _ps("09:10", 1),
            _vote("09:20", 2),
            _vote("09:30", -1, "Build", patchset=1),
            *extra,
        ]
        loaded = _label_item(events)
        item = loaded.work_items[1]
        closed = model.StateEntry(2, "Closed", model.parse_time("2026-11-02T10:00Z", ""))
        loaded.work_items[1] = model.WorkItem(
            item.id, item.type, item.team, item.title, (*item.states, closed)
        )
        return loaded

    (before,) = compute(data([]))
    (after,) = compute(data([_ps("10:30", 2)]))
    assert before.spans == after.spans
    assert before.spans[-1].kind == "ci_failed"


def test_many_negative_labels_resolve_in_linear_time():
    base = model.parse_time("2026-11-02T09:20:00Z", "")
    events = [_ps("09:10", 1), _vote("09:15", 2)]
    for k in range(20000):
        at = model.format_time(base + k * model.SECOND)
        events.append({"kind": "vote", "at": at, "value": -1, "label": "Build", "patchset": 1})
    data = _label_item(events)
    started = time.perf_counter()
    (result,) = compute(data)
    assert time.perf_counter() - started < 3.0
    # each -1 is answered by the next vote on the same patchset; the last by nothing
    assert [s.kind for s in result.spans][-2:] == ["ci_retry", "ci_failed"]


def test_last_of_two_simultaneous_failures_stays_unanswered():
    events = [
        _ps("09:10", 1),
        _vote("09:20", 2),
        _vote("09:30", -1, "Build", patchset=1),
        _vote("09:30", -1, "Build", patchset=1),  # same label, patchset and instant
    ]
    (result,) = compute(_label_item(events))
    assert result.spans[-1].kind == "ci_failed"


def test_ready_after_minus_two_hands_the_change_back_to_review():
    events = [
        _ps("09:10", 1, wip=True),
        {"kind": "ready", "at": "2026-11-02T09:20Z"},
        _vote("09:30", -2, reviewer="r1"),
        {"kind": "ready", "at": "2026-11-02T09:40Z"},  # answered without an upload
        _vote("09:50", 2, reviewer="r2"),  # the -2 still blocks approval
    ]
    (result,) = compute(_label_item(events))
    assert [s.kind for s in result.spans][-2:] == ["rework", "review_wait"]
    assert result.spans[-1].start == model.parse_time("2026-11-02T09:40Z", "")


def _titled(tier):
    items = minimal()["work_items"]
    items[0] |= {"title": "Secret client Zephyr", "team": "Platform"}
    # Closed, because report leaves open cycles out and would print an empty table.
    items[0]["states"].append({"rev": 2, "state": "Closed", "at": "2026-11-03T09:00:00Z"})
    if tier != "absent":
        items[0]["tier"] = tier
    # A link to an unknown work item makes the CLI print a warning too.
    return minimal(work_items=items, topics=[{"id": "t", "wi_ids": [1, 99]}])


@pytest.mark.parametrize("mode", perfetto.MODES)
@pytest.mark.parametrize("tier, shown", [("open", True), ("restricted", False), ("absent", False)])
def test_trace_shows_a_title_only_for_open_items(tier, shown, mode):
    results = compute(model.load(_titled(tier)))
    cycles = [
        e["name"]
        for e in json.loads(perfetto.dumps(results, mode))["traceEvents"]
        if e.get("cat") == "cycle"
    ]
    assert cycles == ["WI 1: Secret client Zephyr" if shown else "WI 1"]
    assert ("Zephyr" in perfetto.dumps(results, mode)) is shown


@pytest.mark.parametrize("tier", ["restricted", "absent", None])
@pytest.mark.parametrize(
    "command",
    [["spans"], ["report"], ["report", "--csv"], ["trace"], ["trace", "--mode", "aligned"]],
)
def test_no_command_discloses_a_restricted_title(tmp_path, capsys, command, tier):
    source = tmp_path / "input.json"
    source.write_text(json.dumps(_titled(tier)), encoding="utf-8")
    out = tmp_path / "out"
    assert main([command[0], str(source), "-o", str(out), *command[1:]]) == 0
    printed = capsys.readouterr()
    written = out.read_text(encoding="utf-8")
    assert "warning" in printed.err
    assert "Platform" in written
    assert "Zephyr" not in written + printed.out + printed.err


def test_item_repr_leaves_the_title_out():
    assert "Zephyr" not in repr(model.load(_titled("open")))


@pytest.mark.parametrize("tier", ["Open", "", "secret", 1, []])
def test_unknown_tier_is_refused_with_its_path(tier):
    with pytest.raises(model.InputError, match=r"work_items\[0\]\.tier: must be one of") as error:
        model.load(_titled(tier))
    assert "Zephyr" not in str(error.value)


def _closed_item(wi_id, title, hours, type="Task", topic=False, tier=None, team="Platform"):
    """A work item closed after ``hours``, and the topic that merged it, if any."""
    end = f"2026-11-02T{9 + hours:02d}:00Z"
    item = {
        "id": wi_id,
        "type": type,
        "team": team,
        "title": title,
        "tier": tier,
        "states": [
            {"rev": 1, "state": "Active", "at": "2026-11-02T09:00Z"},
            {"rev": 2, "state": "Closed", "at": end},
        ],
    }
    events = [_ps("09:30", 1), {"kind": "merged", "at": end}]
    change = {"number": wi_id, "repo": "core", "events": events}
    return item, [{"id": f"t{wi_id}", "wi_ids": [wi_id], "changes": [change]}] if topic else []


def _activity_input(*pairs):
    return minimal(work_items=[i for i, _ in pairs], topics=[t for _, ts in pairs for t in ts])


IMPLEMENTATION = _closed_item(1, "Add a flag", 2, topic=True)
DECOMPOSITION = _closed_item(2, "[Decomposition] SRS 7", 5)
UNCLASSIFIED = _closed_item(3, "Write notes", 8)


def _summary(data):
    return report.summary(compute(model.load(data)))


def test_activities_get_separate_rows_and_leave_implementation_alone():
    rows = _summary(_activity_input(IMPLEMENTATION, DECOMPOSITION, UNCLASSIFIED))
    cycles = [(r["activity"], r["work_items"], r["p50_h"]) for r in rows if r["kind"] == "cycle"]
    assert cycles == [("implementation", 1, 2), ("decomposition", 1, 5), ("unclassified", 1, 8)]
    alone = _summary(_activity_input(IMPLEMENTATION))
    assert [r for r in rows if r["activity"] == "implementation"] == alone


def test_bugs_have_no_activity_and_their_own_rows():
    bug = _closed_item(4, "[Decomposition] is misspelled", 3, type="Bug", topic=True)
    results = compute(model.load(_activity_input(IMPLEMENTATION, bug)))
    assert results[1].activity is None and results[1].flags == set()
    rows = report.summary(results)
    assert [r for r in rows if r["activity"] == "Bug"] == _summary(_activity_input(bug))
    assert report.task_notes(results) == ["Platform: 0 of 1 closed Tasks unclassified (0%)"]


@pytest.mark.parametrize(
    "title, activity",
    [
        ("[Decomposition] SRS 7", "decomposition"),
        ("  [DECOMPOSITION]SRS 7", "decomposition"),
        ("Fix the [Decomposition] prefix", "implementation"),
        ("Decomposition of SRS 7", "implementation"),
    ],
)
def test_prefix_wins_over_a_topic_and_is_flagged(title, activity):
    (result,) = compute(model.load(_activity_input(_closed_item(1, title, 2, topic=True))))
    assert result.activity == activity
    assert ("decomposition_with_topic" in result.flags) == (activity == "decomposition")


@pytest.mark.parametrize("as_csv", [False, True])
def test_report_prints_the_unclassified_share_and_flagged_items(tmp_path, capsys, as_csv):
    flagged = _closed_item(5, "[Decomposition] client name", 1, topic=True, tier="restricted")
    path = tmp_path / "in.json"
    path.write_text(
        json.dumps(_activity_input(IMPLEMENTATION, DECOMPOSITION, UNCLASSIFIED, flagged))
    )
    assert main(["report", str(path), *(["--csv"] if as_csv else [])]) == 0
    out, err = capsys.readouterr()
    notes = err if as_csv else out
    assert "Platform: 1 of 4 closed Tasks unclassified (25%)" in notes
    assert "Decomposition Tasks with a topic: 5\n" in notes
    assert "client name" not in out + err
    if as_csv:
        assert {r["activity"] for r in csv.DictReader(out.splitlines())} == set(model.ACTIVITIES)


def test_decomposition_prefix_is_an_option(tmp_path, capsys):
    path = tmp_path / "in.json"
    path.write_text(json.dumps(_activity_input(_closed_item(1, "breakdown: SRS 7", 2, topic=True))))
    assert main(["report", str(path), "--decomposition-prefix", "Breakdown:"]) == 0
    assert "| Platform | decomposition | cycle |" in capsys.readouterr().out
    out = tmp_path / "trace.json"
    args = ["trace", str(path), "-o", str(out), "--decomposition-prefix", "Breakdown:"]
    assert main(args) == 0
    assert "decomposition_with_topic" in out.read_text()
    with pytest.raises(SystemExit) as refused:
        main(["report", str(path), "--decomposition-prefix", " "])
    assert refused.value.code == 2


def test_notes_count_closed_tasks_per_team_and_flag_unstarted_ones():
    still_open = _closed_item(4, "Investigate", 1)
    still_open[0]["states"].pop()
    unstarted = _closed_item(5, "[Decomposition] SRS 9", 1, topic=True)
    unstarted[0]["states"] = [{"rev": 1, "state": "Proposed", "at": "2026-11-02T09:00Z"}]
    teamless = _closed_item(6, "Tidy up", 1, team="")
    data = _activity_input(IMPLEMENTATION, UNCLASSIFIED, still_open, unstarted, teamless)
    assert report.task_notes(compute(model.load(data))) == [
        "No team: 1 of 1 closed Tasks unclassified (100%)",
        "Platform: 1 of 2 closed Tasks unclassified (50%)",
        "Decomposition Tasks with a topic: 5",
    ]


def test_a_custom_prefix_keeps_its_trailing_space():
    item = model.load(_activity_input(_closed_item(1, "Planner fix", 1))).work_items[1]
    assert item.activity(False, "Plan ") == "unclassified"
    assert item.activity(False, " planner ") == "decomposition"


def _verified_bug(nightlies, states=(), merges=("09:30",), as_of="2026-11-06T00:00:00Z"):
    """Spans after the merge of an SRS-linked Bug, as (kind, start, end, flags)."""
    bug = {
        "id": 1,
        "type": "Bug",
        "srs_linked": True,
        "states": [
            {"rev": i, "state": state, "at": f"2026-11-02T{at}Z"}
            for i, (state, at) in enumerate((("Active", "09:00"), *states))
        ],
    }
    changes = [
        {"number": n, "repo": "core", "events": [{"kind": "merged", "at": f"2026-11-02T{at}Z"}]}
        for n, at in enumerate(merges, 1)
    ]
    topics = [{"id": "t", "wi_ids": [1], "changes": changes}]
    data = minimal(work_items=[bug], topics=topics, as_of=as_of)
    if nightlies is not None:
        data["nightlies"] = nightlies
    (result,) = compute(model.load(data))
    return [
        (s.kind, model.format_time(s.start)[11:16], model.format_time(s.end)[11:16], s.flags)
        for s in result.spans
        if s.start >= model.parse_time(f"2026-11-02T{merges[0]}Z", "")
    ]


def _nightly(id, at, changes=(), unknown=(), result="pass"):
    finished_at = f"2026-11-02T{at}Z"
    return {
        "id": id,
        "finished_at": finished_at,
        "result": result,
        "changes": list(changes),
        "unknown": list(unknown),
    }


CLOSED_AT_NOON = (("Closed", "12:00"),)


def test_missing_nightly_data_is_not_the_same_as_no_nightlies():
    assert _verified_bug(None, CLOSED_AT_NOON) == [
        ("close_lag", "09:30", "12:00", ("no_nightly_data",))
    ]
    assert _verified_bug([], CLOSED_AT_NOON) == [
        ("nightly_wait", "09:30", "12:00", ("closed_before_nightly",))
    ]


def test_an_open_bug_waits_without_the_closed_flag():
    running = {"id": 1, "changes": [1]}
    spans = _verified_bug([running], (("Resolved", "09:30"),), as_of="2026-11-02T11:00:00Z")
    assert spans == [("nightly_wait", "09:30", "11:00", ())]


def test_a_nightly_at_the_close_leaves_no_verification_and_no_flag():
    assert _verified_bug([_nightly(1, "12:00", [1])], CLOSED_AT_NOON) == [
        ("nightly_wait", "09:30", "12:00", ())
    ]


def test_a_nightly_finished_while_closed_leaves_only_verification():
    # Closed too early, back to Resolved without new code: the fix is already in a nightly.
    # Two nightlies ended before that span, so the unknown in the first can't move the split.
    states = (("Closed", "10:00"), ("Resolved", "11:00"), ("Closed", "12:00"))
    nightlies = [_nightly(1, "10:20", unknown=[1]), _nightly(2, "10:40", [1])]
    assert _verified_bug(nightlies, states) == [
        ("nightly_wait", "09:30", "10:00", ("closed_before_nightly",)),
        ("closed_interim", "10:00", "11:00", ()),
        ("verify_wait", "11:00", "12:00", ()),
    ]


def test_a_change_merged_during_the_wait_must_reach_the_nightly_too():
    nightlies = [_nightly(1, "10:15", [1]), _nightly(2, "11:00", [1, 2])]
    assert _verified_bug(nightlies, CLOSED_AT_NOON, merges=("09:30", "10:00")) == [
        ("nightly_wait", "09:30", "11:00", ()),
        ("verify_wait", "11:00", "12:00", ()),
    ]


def test_a_nightly_known_to_lack_one_change_is_not_unknown():
    nightlies = [_nightly(1, "10:15", unknown=[1]), _nightly(2, "11:00", [1, 2])]
    spans = _verified_bug(nightlies, CLOSED_AT_NOON, merges=("09:30", "09:30"))
    assert [s[0] for s in spans] == ["nightly_wait", "verify_wait"]


def test_an_unknown_nightly_without_a_later_good_one_leaves_the_split_unknown():
    assert _verified_bug([_nightly(1, "11:00", unknown=[1])], CLOSED_AT_NOON) == [
        ("close_lag", "09:30", "12:00", ("nightly_unknown",))
    ]


def test_the_earliest_usable_nightly_counts_whatever_the_file_order():
    nightlies = [
        _nightly(3, "11:00", [1]),
        _nightly(2, "10:15", [1]),
        _nightly(1, "10:00", [1], result="infra"),
    ]
    assert [s[2] for s in _verified_bug(nightlies, CLOSED_AT_NOON)] == ["10:15", "12:00"]


def test_a_change_merged_after_an_abandon_is_awaited():
    raw = json.loads(scenario("29_").read_text())
    change = next(c for t in raw["topics"] for c in t["changes"] if c["number"] == 1451)
    change["events"].insert(1, {"kind": "abandoned", "at": "2026-11-02T09:20:00Z"})
    result = next(r for r in compute(model.load(raw)) if r.item.id == 145)
    # Nightly 3 has only the other change, so the wait lasts until nightly 4.
    assert result.spans[-1].kind == "verify_wait"
    assert model.format_time(result.spans[-1].start) == "2026-11-05T03:00:00Z"


def test_a_failed_nightly_verifies_a_bug_when_it_has_the_changes():
    failed = _nightly(1, "10:15", [1], result="fail")
    later = _nightly(2, "11:00", [1])
    spans = _verified_bug([failed, later], CLOSED_AT_NOON)
    assert [(s[0], s[2]) for s in spans] == [("nightly_wait", "10:15"), ("verify_wait", "12:00")]
    # It may have had them: the split is unknown.
    unknown = _nightly(1, "10:15", unknown=[1], result="fail")
    assert _verified_bug([unknown, later], CLOSED_AT_NOON)[0][3] == ("nightly_unknown",)
    # It built nothing, so the Bug waits for the next one.
    unbuilt = {"id": 1, "finished_at": failed["finished_at"], "result": "fail"}
    assert _verified_bug([unbuilt, later], CLOSED_AT_NOON)[0][2] == "11:00"


def test_an_abandoned_change_is_not_awaited():
    raw = json.loads(scenario("28_").read_text())
    dropped = [
        {"kind": "merged", "at": "2026-11-02T10:30:00Z"},
        {"kind": "abandoned", "at": "2026-11-02T10:40:00Z"},
    ]
    raw["topics"][0]["changes"].append({"number": 1409, "repo": "core", "events": dropped})
    result = compute(model.load(raw))[0]
    assert [s.kind for s in result.spans[-2:]] == ["nightly_wait", "verify_wait"]


@pytest.mark.parametrize(
    "nightly",
    [{"id": 1}]
    + [
        {**_nightly(1, "10:00", result=result), "changes": None}
        for result in ("fail", "infra", "canceled")
    ],
)
def test_a_nightly_that_cannot_verify_needs_no_changes(nightly):
    assert model.load(minimal(nightlies=[nightly])).nightlies[0].changes == frozenset()


def test_a_null_srs_link_counts_as_unlinked():
    item = {**minimal()["work_items"][0], "srs_linked": None}
    assert model.load(minimal(work_items=[item])).work_items[1].srs_linked is False


def test_each_file_keeps_its_own_nightlies():
    raws = [json.loads(scenario("28_").read_text()), json.loads(scenario("30_").read_text())]
    del raws[1]["nightlies"]
    results = {r.item.id: r for r in compute(model.merge([model.load(raw) for raw in raws]))}
    assert [s.kind for s in results[140].spans[-2:]] == ["nightly_wait", "verify_wait"]
    assert results[147].spans[-1].kind == "close_lag"
    assert results[147].spans[-1].flags == ("no_nightly_data",)


@pytest.mark.parametrize(
    "change, message",
    [
        ({"nightlies": {}}, "input.nightlies: must be a list"),
        ({"nightlies": [None]}, r"nightlies\[0\]: must be an object"),
        ({"nightlies": [_nightly(1, "10:00", [1], [1])]}, "both in changes and unknown"),
        ({"nightlies": [_nightly(1, "10:00", ["1"])]}, r"nightlies\[0\]\.changes: must be an int"),
        ({"nightlies": [_nightly(1, "10:00", result="ok")]}, r"nightlies\[0\]\.result"),
        ({"nightlies": [_nightly(1, "10:00", result=None)]}, "go together"),
        (
            {"nightlies": [{"id": 1, "finished_at": "2026-11-02T10:00Z", "result": "pass"}]},
            r"nightlies\[0\]\.changes: a pass nightly needs a list",
        ),
        ({"nightlies": [_nightly(1, "10:00"), _nightly(1, "11:00")]}, "ids repeat"),
        (
            {"nightlies": [{**_nightly(1, "10:00", unknown=[1], result="fail"), "changes": None}]},
            r"nightlies\[0\]\.changes: a fail nightly with unknown needs a list too",
        ),
        (
            {"work_items": [{**minimal()["work_items"][0], "srs_linked": "yes"}]},
            r"work_items\[0\]\.srs_linked: must be true or false",
        ),
    ],
)
def test_bad_nightly_data_is_refused(change, message):
    with pytest.raises(model.InputError, match=message):
        model.load(minimal(**change))


def test_a_restored_change_keeps_its_wip_flag_and_ci_labels():
    cases = {"wip": [], "ready": [{"kind": "ready", "at": "2026-11-02T09:20Z"}]}
    kinds = {}
    for name, ready in cases.items():
        events = [
            _ps("09:10", 1, wip=True),
            *ready,
            _vote("09:30", 2),
            _vote("09:40", 1, "Build"),
            {"kind": "abandoned", "at": "2026-11-02T10:00Z"},
            {"kind": "restored", "at": "2026-11-02T11:00Z"},
        ]
        change = {"number": 1, "repo": "core", "events": events}
        data = minimal(
            topics=[{"id": "t", "wi_ids": [1], "changes": [change]}],
            labels={"mandatory": ["Build"]},
        )
        (result,) = compute(model.load(data))
        kinds[name] = result.spans[-1].kind
    # A WIP change is still with its author; a ready one has its approval and its CI pass.
    assert kinds == {"wip": "coding", "ready": "submit_wait"}
