"""CI per Gerrit label: missing labels on a wait, one lane per label, builds linked to labels."""

import csv
import io
import json
from pathlib import Path

import pytest

from workflow_automations.cycle_time import model, perfetto, report
from workflow_automations.cycle_time.spans import CI_WAIT_KINDS, compute

SCENARIOS = Path(__file__).parent / "scenarios"
DAY = "2026-11-02T"


def at(clock):
    return model.parse_time(f"{DAY}{clock}:00Z", "")


def results_of(name):
    (path,) = SCENARIOS.glob(f"{name}*.json")
    return {r.item.id: r for r in compute(model.read(path))}


def lanes(result, mode="calendar"):
    """Label lane name → [(kind, start, end, missing changes)], times as HH:MM or minutes."""
    events = perfetto.export([result], mode)["traceEvents"]
    names = {e["tid"]: e["args"]["name"] for e in events if e["name"] == "thread_name"}
    out = {}
    for e in events:
        if e.get("cat") == "label":
            end = e["ts"] + e["dur"]
            if mode == "calendar":
                times = [model.format_time(t)[11:16] for t in (e["ts"], end)]
            else:
                times = [t // (60 * model.SECOND) for t in (e["ts"], end)]
            row = (e["name"], *times, e["args"]["missing_changes"])
            out.setdefault(names[e["tid"]], []).append(row)
    return out


def one_change(events, builds=(), labels=("Build",)):
    data = {
        "schema": model.SCHEMA,
        "version": 1,
        "as_of": f"{DAY}12:00:00Z",
        "labels": {"mandatory": list(labels)},
        "work_items": [
            {
                "id": 1,
                "type": "Task",
                "team": "T",
                "states": [{"rev": 1, "state": "Active", "at": f"{DAY}09:00:00Z"}],
            }
        ],
        "topics": [
            {
                "id": "t",
                "name": "fix",
                "wi_ids": [1],
                "changes": [
                    {
                        "number": 7,
                        "repo": "r",
                        "events": [{"at": f"{DAY}{c}:00Z", "kind": k, **kw} for c, k, kw in events],
                    }
                ],
                "builds": [
                    {
                        "id": i,
                        "queued_at": f"{DAY}{q}:00Z",
                        "started_at": f"{DAY}{q}:00Z",
                        "finished_at": f"{DAY}{f}:00Z",
                        "result": "pass",
                        **kw,
                    }
                    for i, (q, f, kw) in enumerate(builds, start=1)
                ],
            }
        ],
    }
    (result,) = compute(model.load(data))
    return result


def vote(clock, value, label="Build", patchset=1):
    return (clock, "vote", {"label": label, "value": value, "patchset": patchset})


UPLOAD = ("09:10", "patchset", {"patchset": 1})
APPROVED = ("09:20", "vote", {"value": 2})


def test_a_ci_wait_lists_every_label_it_waited_on():
    spans = [s for s in results_of("33_")[330].spans if s.missing]
    build_test = [(n, label) for n in (3301, 3302) for label in ("Build", "Test")]
    everything = tuple(sorted([*build_test, (3302, "Lint")]))
    lint = ((3302, "Lint"),)
    assert [(s.kind, s.missing) for s in spans] == [
        ("ci_queue", everything),
        ("ci_run", everything),
        ("ci_retry", lint),
        ("ci_queue", lint),
        ("ci_run", lint),
    ]


def test_only_ci_waits_list_labels_and_only_with_rules():
    untriggered = one_change([UPLOAD, APPROVED])
    assert untriggered.spans[-1].kind == "unattributed"
    for result in [untriggered, *results_of("25_").values(), *results_of("01_").values()]:
        for span in result.spans:
            is_wait = result.label_rules is not None and span.kind in CI_WAIT_KINDS
            assert bool(span.missing) == is_wait, span


def test_missing_labels_reach_the_csv_and_the_trace():
    result = results_of("33_")[330]
    rows = list(csv.DictReader(io.StringIO(report.spans_csv([result]))))
    assert [r["missing_labels"] for r in rows if r["kind"] == "ci_retry"] == ["3302 Lint"]
    assert {r["missing_labels"] for r in rows if r["kind"] in ("coding", "submit_wait")} == {""}
    spans = [e for e in perfetto.export([result])["traceEvents"] if e.get("cat") == "span"]
    listed = {e["name"]: e["args"].get("missing_labels") for e in spans}
    assert listed["ci_retry"] == ["3302 Lint"] and listed["submit_wait"] is None


def test_each_label_has_its_own_lane_and_verdict():
    assert lanes(results_of("33_")[330]) == {
        "WI 330 · CI wi-330 · Build": [
            ("ci_queue", "10:00", "10:05", [3301, 3302]),
            ("ci_run", "10:05", "10:30", [3301, 3302]),
            ("passed", "10:30", "11:30", []),
        ],
        "WI 330 · CI wi-330 · Lint": [
            ("ci_queue", "10:00", "10:02", [3302]),
            ("ci_run", "10:02", "10:20", [3302]),
            ("ci_retry", "10:20", "11:00", [3302]),
            ("ci_queue", "11:00", "11:05", [3302]),
            ("ci_run", "11:05", "11:15", [3302]),
            ("passed", "11:15", "11:30", []),
        ],
        "WI 330 · CI wi-330 · Test": [
            ("ci_queue", "10:00", "10:05", [3301, 3302]),
            ("ci_run", "10:05", "10:30", [3301, 3302]),
            ("passed", "10:30", "11:30", []),
        ],
    }


def test_a_label_answered_by_new_code_is_rework_on_its_lane_only():
    found = lanes(results_of("25_")[130])
    lint = found["WI 130 · CI wi-130 · Lint"]
    assert [row[0] for row in lint] == ["ci_queue", "ci_run", "rework", "ci_wait"] + [
        "ci_queue",
        "ci_run",
        "passed",
    ]
    assert lint[2] == ("rework", "10:20", "10:50", [1302])
    assert "rework" not in {row[0] for row in found["WI 130 · CI wi-130 · Build"]}


def test_a_wait_keeps_a_label_that_went_missing_during_it():
    events = [UPLOAD, APPROVED, vote("09:20", 1), vote("09:40", 0), vote("09:50", 1)]
    result = one_change(events, [("09:20", "10:00", {})], labels=("Build", "Test"))
    (wait,) = [s for s in result.spans if s.kind == "ci_run"]
    assert wait.missing == ((7, "Build"), (7, "Test"))


def test_a_lane_keeps_a_change_that_joined_the_wait_later():
    data = json.loads((SCENARIOS / "33_builds_linked_to_labels.json").read_text())
    late = data["topics"][0]["changes"][0]  # Ready at 10:20 while 3302 is Ready at 10:00
    late["events"][1]["at"] = f"{DAY}10:20:00Z"
    data["topics"][0]["builds"] = []
    result = compute(model.load(data))[0]
    build = lanes(result)["WI 330 · CI wi-330 · Build"]
    # One WIP change doesn't hide that the ready one waits.
    assert build[0] == ("ci_wait", "10:00", "10:30", [3301, 3302])


def test_a_lane_wait_unites_the_changes_missing_the_label():
    data = json.loads((SCENARIOS / "33_builds_linked_to_labels.json").read_text())
    topic = data["topics"][0]
    topic["builds"] = []
    late = topic["changes"][0]
    late["events"] = [e | {"at": f"{DAY}10:10:00Z"} for e in late["events"][:3]]
    result = compute(model.load(data))[0]
    first = lanes(result)["WI 330 · CI wi-330 · Build"][0]
    assert first == ("ci_wait", "10:00", "12:00", [3301, 3302])


def test_a_stale_build_does_not_run_on_a_lane():
    events = [UPLOAD, ("09:30", "patchset", {"patchset": 2})]
    result = one_change(events, [("09:20", "10:00", {})])
    assert [row[:3] for row in lanes(result)["WI 1 · CI fix · Build"]] == [
        ("ci_wait", "09:10", "09:20"),
        ("ci_run", "09:20", "09:30"),
        ("ci_wait", "09:30", "12:00"),
    ]


def test_a_lane_ends_with_the_cycle_though_the_topic_stays_open():
    data = json.loads((SCENARIOS / "33_builds_linked_to_labels.json").read_text())
    for change in data["topics"][0]["changes"]:
        change["events"] = [e for e in change["events"] if e["kind"] != "merged"]
    result = compute(model.load(data))[0]
    assert result.cutoff > result.cycle_end
    assert {rows[-1][2] for rows in lanes(result).values()} == {"12:00"}


def test_a_label_no_change_requires_has_no_lane():
    names = {name.rsplit(" · ", 1)[1] for name in lanes(results_of("25_")[131])}
    assert names == {"Build", "Test"}  # Lint is only required on platform/b
    assert lanes(results_of("01_")[101]) == {}


def test_label_lanes_are_clipped_at_the_aligned_cycle_start():
    result = one_change(
        [("08:30", "patchset", {"patchset": 1}), vote("09:30", 1), ("10:00", "merged", {})]
    )
    assert lanes(result, "aligned") == {
        "WI 1 · CI fix · Build": [("ci_wait", 0, 30, [7]), ("passed", 30, 60, [])]
    }
    events = perfetto.export([result], "aligned")["traceEvents"]
    clipped = [e["args"].get("clipped") for e in events if e.get("cat") == "label"]
    assert clipped == [True, None]
    assert lanes(result)["WI 1 · CI fix · Build"][0] == ("ci_wait", "08:30", "09:30", [7])


def test_a_wip_change_waits_for_no_label_until_a_build_runs():
    events = [("09:10", "patchset", {"patchset": 1, "wip": True}), ("10:00", "ready", {})]
    result = one_change(events, [("09:30", "09:40", {})])
    assert lanes(result)["WI 1 · CI fix · Build"] == [
        ("ci_run", "09:30", "09:40", [7]),
        ("ci_wait", "10:00", "12:00", [7]),
    ]


@pytest.mark.parametrize(
    "labels, kind",
    [
        ({"labels": ["Build"]}, "ci_retry"),
        ({}, "ci_retry"),  # unknown labels: any build of the topic may be the re-run
        ({"labels": ["Lint"]}, "ci_failed"),
        ({"labels": []}, "ci_failed"),
    ],
)
def test_a_rerun_is_a_build_that_can_set_the_failed_label(labels, kind):
    result = one_change([UPLOAD, APPROVED, vote("09:30", -1)], [("10:00", "10:10", labels)])
    after = [s for s in result.spans if s.start == at("09:30")]
    assert [s.kind for s in after] == [kind]


def test_new_code_on_one_change_outranks_an_unanswered_failure_on_another():
    data = json.loads((SCENARIOS / "33_builds_linked_to_labels.json").read_text())
    topic = data["topics"][0]
    topic["builds"] = []
    a, b = (c["events"][:3] for c in topic["changes"])  # upload, Ready, +2
    failed = {"kind": "vote", "label": "Build", "value": -1, "patchset": 1}
    failed["at"] = f"{DAY}10:20:00Z"
    upload = {"kind": "patchset", "patchset": 2, "at": f"{DAY}10:40:00Z"}
    topic["changes"][0]["events"] = [*a, failed, upload]
    topic["changes"][1]["events"] = [*b, failed]
    result = compute(model.load(data))[0]
    kinds = {s.start: s.kind for s in result.spans}
    assert (kinds[at("10:20")], kinds[at("10:40")]) == ("rework", "ci_failed")


def test_a_build_of_a_label_already_positive_books_no_ci_time():
    events = [UPLOAD, APPROVED, vote("09:30", 1)]
    known = one_change(events, [("10:00", "10:10", {"labels": ["Build"]})])
    assert [s.kind for s in known.spans][-1] == "submit_wait"
    assert "ci_run" not in {s.kind for s in known.spans}
    unknown = one_change(events, [("10:00", "10:10", {})])
    assert "ci_run" in {s.kind for s in unknown.spans}


def test_a_build_counts_where_no_label_is_required():
    # Spec topics run with an empty label set and keep their build time.
    result = one_change([UPLOAD, APPROVED], [("10:00", "10:10", {"labels": ["Build"]})], labels=())
    assert "ci_run" in {s.kind for s in result.spans}


@pytest.mark.parametrize("labels", ["Build", [1], [""]])
def test_bad_build_labels_are_refused(labels):
    with pytest.raises(model.InputError, match=r"builds\[0\]\.labels"):
        one_change([UPLOAD], [("10:00", "10:10", {"labels": labels})])


def test_build_slices_name_their_labels():
    events = perfetto.export([results_of("33_")[330]])["traceEvents"]
    runs = {e["args"]["build"]: e["args"].get("labels") for e in events if e.get("cat") == "ci"}
    assert runs[33001] == ["Build", "Test"] and runs[33004] == ["Lint"]
