"""bga captures of CI builds: landed from the share, normalized, drawn beside their build."""

import io
import json
import shutil
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from workflow_automations.cycle_time import cli, landing, model, perfetto
from workflow_automations.cycle_time.ingest import bga, logs, pipelines
from workflow_automations.cycle_time.normalize import Pseudonyms, WorkItemInput, normalize
from workflow_automations.cycle_time.spans import compute
from workflow_automations.cycle_time.store import LandingStore

SCENARIO = Path(__file__).parent / "scenarios" / "34_bga_captured_build.json"
KINDS = pipelines.DefinitionMap.from_mapping({"10": "review"})
QUEUED = datetime(2026, 12, 2, 10, 30, tzinfo=UTC)
S = 1_000_000


def us(seconds):
    """Microseconds since the epoch, ``seconds`` after the run was queued."""
    return int(QUEUED.timestamp()) * S + round(seconds * S)


def span(element, kind, start, end, status="SUCCESS"):
    resource = {"BUILD": "PROCESS", "PUSH": "UPLOAD"}.get(kind, "DOWNLOAD")
    return {
        "task_key": f"{element}|{kind}|{kind}|0",
        "ts_us": us(start),
        "dur_us": us(end) - us(start),
        "resources": [resource],
        "primary_resource": resource,
        "status": status,
    }


def capture(start=300, end=900, spans=None, **context):
    """``run-context.json`` and ``trace.json`` in bga's shape (run-context/v9, trace/v9)."""
    data = {
        "trace_epsilon_us": 50000,
        "max_jobs": 4,
        "host": "builder-17.example.test",
        "wall_clock": {
            "start_us": us(start),
            "end_us": us(end),
            "start_us_source": "log_timestamp",
        },
        "queue_seam": {"requested_at_us": us(0), "queue_wait_us": 300 * S},
        "build_outcome": {
            "failed_elements": [],
            "failed_count": 0,
            "replayed_failures": [],
            "interrupted": False,
        },
        "queue_summary": {
            "fetch": {"processed": 2, "skipped": 7, "failed": 0},
            "build": {"processed": 2, "skipped": 7, "failed": 0},
        },
        "build_class": {"type": "review", "variant": {"sanitizer": "address", "arch": "aarch64"}},
        "jobserver": {"mode": "auto"},
    }
    data.update(context)
    if spans is None:
        spans = [
            span("libc.bst", "FETCH", 310, 330),
            span("app.bst", "FETCH", 310, 420),
            span("libc.bst", "BUILD", 330, 400),
            span("app.bst", "BUILD", 420, 800),
            span("libc.bst", "PUSH", 400, 805),
        ]
    return data, {"spans": spans, "phases": []}


def write_run(folder, files):
    folder.mkdir(parents=True, exist_ok=True)
    for name, data in zip(("run-context.json", "trace.json"), files, strict=True):
        (folder / name).write_text(json.dumps(data))


def write_bundle(path, files, manifest=None):
    """The member order of ``bga bundle --export``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    members = {
        "bundle.json": manifest or {"schema": "bundle-manifest/v1", "stamp": "20261202T103500Z"},
        "capture/run/graph.json": {},
        "capture/run/trace.json": files[1],
        "capture/run/run-context.json": files[0],
        "capture/plane2.json": {},
    }
    with tarfile.open(path, "w:gz") as archive:
        for name, data in members.items():
            body = json.dumps(data).encode()
            info = tarfile.TarInfo(name)
            info.size = len(body)
            archive.addfile(info, io.BytesIO(body))


class Clock:
    now = datetime(2026, 12, 3, tzinfo=UTC)

    def __call__(self):
        self.now += timedelta(seconds=1)
        return self.now


class Desk:
    def __init__(self, tmp_path, store):
        self.store, self.share = store, tmp_path / "share"
        self.dir = self.share / "7001"
        self.dir.mkdir(parents=True)

    def rules(self, glob="bga*/run-context.json"):
        tool = {"name": "b", "glob": "*.log", "start": "(?P<ts>x)", "finish": "(?P<ts>x)"}
        data = {"zone": "UTC", "dir_template": "{id}", "tools": [tool]}
        return logs.LogRules.from_mapping(data if glob is None else {**data, "bga_glob": glob})

    def walk(self, glob="bga*/run-context.json"):
        runs, _ = pipelines.read_runs(self.store, KINDS)
        return logs.land_logs(self.store, self.share, self.rules(glob), runs)

    def normalized(self, glob="bga*/run-context.json"):
        result = normalize(
            self.store,
            as_of="2026-12-31T00:00:00Z",
            work_items=[
                WorkItemInput(
                    id=11,
                    type="Task",
                    team="kernel",
                    title="Synthetic task",
                    states=((1, "Active", "2026-12-02T08:00:00Z"),),
                )
            ],
            pseudonyms=Pseudonyms(b"0123456789abcdef"),
            definitions=KINDS,
            rules=self.rules(glob),
        )
        model.load(result.data)
        (build,) = result.data["topics"][0]["builds"]
        return build, [p for p in result.problems if "capture" in p]

    def payloads(self):
        return self.store.latest(logs.SOURCE, logs.CAPTURE_KIND)


@pytest.fixture
def desk(tmp_path):
    change = {
        "id": "p~201",
        "_number": 201,
        "project": "platform/kernel",
        "branch": "master",
        "topic": "wi-11",
        "status": "NEW",
        "created": "2026-12-02 10:00:00.000000000",
        "updated": "2026-12-02 10:00:00.000000000",
        "owner": {"_account_id": 1},
        "current_revision": "a" * 40,
        "revisions": {
            "a" * 40: {
                "_number": 1,
                "kind": "REWORK",
                "created": "2026-12-02 10:00:00.000000000",
                "uploader": {"_account_id": 1},
                "commit": {"message": "Synthetic\n\nTFS: #11\n"},
            }
        },
        "messages": [],
    }
    run = {
        "id": 7001,
        "buildNumber": "7001",
        "definition": {"id": 10, "name": "review"},
        "status": "completed",
        "result": "succeeded",
        "queueTime": "2026-12-02T10:30:00Z",
        "startTime": "2026-12-02T10:32:00Z",
        "finishTime": "2026-12-02T11:00:00Z",
        "templateParameters": {"topic": "wi-11"},
    }
    with LandingStore.create(tmp_path / "landing.sqlite", clock=Clock()) as store:
        with store.run("gerrit", meta={"gerrit_version": "3.9.1"}) as landed:
            landed.put_json("change", 201, change)
        with store.run(pipelines.SOURCE) as landed:
            landed.put_json(pipelines.KIND, 7001, run)
        yield Desk(tmp_path, store)


def seconds(entry):
    """An input record's start and finish, in seconds after the queue time."""
    return tuple(
        (model.parse_time(entry[key], key) - us(0)) / S for key in ("started_at", "finished_at")
    )


def phases(build, index=0):
    return [(p["kind"], *seconds(p)) for p in build["captures"][index]["phases"]]


# ------------------------------------------------------------- landing and normalizing


def test_a_capture_beside_the_logs_reaches_its_build(desk):
    write_run(desk.dir / "bga", capture())
    assert desk.walk().captures == 1
    build, problems = desk.normalized()
    assert problems == []
    (found,) = build["captures"]
    assert seconds(found) == (300, 900)
    assert found["path"] == "bga/run-context.json"
    # Build wins over fetch, fetch over push; the phases add up to the whole run.
    assert phases(build) == [
        ("other", 300, 310),
        ("fetch", 310, 330),
        ("build", 330, 400),
        ("fetch", 400, 420),
        ("build", 420, 800),
        ("push", 800, 805),
        ("other", 805, 900),
    ]
    assert found["longest"] == [
        {"element": "app.bst", "duration_s": 380.0},
        {"element": "libc.bst", "duration_s": 70.0},
    ]
    assert {k: found[k] for k in ("built", "cached", "failed", "interrupted")} == {
        "built": 2,
        "cached": 7,
        "failed": 0,
        "interrupted": False,
    }
    assert found["queue_wait_s"] == 300
    assert found["build_class"] == "review arch=aarch64 sanitizer=address"
    assert found["jobserver"] == "auto"
    # The build's own times still come from the pipeline.
    assert seconds(build) == (120, 1800) and build["ts_source"] == "ado_pipeline"


def test_the_landed_excerpt_names_no_host(desk):
    write_run(desk.dir / "bga", capture())
    desk.walk()
    (record,) = desk.payloads()
    assert record.object_id == "7001/bga/run-context.json"
    assert b"builder-17" not in record.body


def test_a_bundle_gives_the_same_capture_as_its_directory(desk):
    write_run(desk.dir / "bga", capture())
    write_bundle(desk.dir / "bga" / "x.bga-bundle.tar.gz", capture())
    assert desk.walk("bga/*.tar.gz").captures == 1
    bundled, _ = desk.normalized("bga/*.tar.gz")
    assert desk.walk("bga/[rx]*").captures == 2
    both, problems = desk.normalized("bga/[rx]*")
    assert problems == [] and len(both["captures"]) == 1  # one capture, stored twice
    for build in (bundled, both):
        build["captures"][0].pop("path")
    assert bundled == both


def test_without_a_rule_nothing_is_looked_for_or_landed(desk):
    write_run(desk.dir / "bga", capture())
    assert desk.walk(None).captures == 0
    (listing,) = desk.store.latest(logs.SOURCE, logs.DIR_KIND)
    assert set(listing.json()) == {"found", "path", "globs", "logs", "manifests"}
    build, problems = desk.normalized(None)
    assert "captures" not in build and problems == []


def test_a_capture_outlives_the_share_and_a_newer_version_replaces_it(desk):
    write_run(desk.dir / "bga", capture())
    desk.walk()
    write_run(desk.dir / "bga", capture(end=960))
    desk.walk()
    shutil.rmtree(desk.dir / "bga")
    desk.walk()
    build, problems = desk.normalized()
    assert [seconds(c) for c in build["captures"]] == [(300, 960)] and problems == []
    shutil.rmtree(desk.dir)
    desk.walk()
    assert len(desk.normalized()[0]["captures"]) == 1
    # A changed glob makes the latest walk authoritative, as for logs.
    desk.dir.mkdir()
    desk.walk("other/run-context.json")
    assert "captures" not in desk.normalized("other/run-context.json")[0]


def test_two_captures_of_one_run_are_both_kept_in_time_order(desk):
    write_run(desk.dir / "bga-arm", capture(start=700, end=950, spans=[]))
    write_run(desk.dir / "bga-x86", capture())
    desk.walk()
    build, _ = desk.normalized()
    assert [c["path"] for c in build["captures"]] == [
        "bga-x86/run-context.json",
        "bga-arm/run-context.json",
    ]
    assert phases(build, 1) == [("other", 700, 950)]


@pytest.mark.parametrize(
    "files, problem",
    [
        (capture(wall_clock=None), "it has no wall clock"),
        (
            capture(
                wall_clock={"start_us": us(1), "end_us": us(9), "start_us_source": "file_mtime"}
            ),
            "its start is not a measured time (source 'file_mtime')",
        ),
        (
            capture(wall_clock={"start_us": us(1), "end_us": us(9)}),
            "its start is not a measured time (source None)",
        ),
        (capture(start=900, end=300), "it ends before it starts"),
        (capture(start=300, end=1e10), "it has no wall clock"),  # a clock in the year 2343
        (capture(spans=[{"task_key": "a.bst|BUILD|BUILD|0"}]), "with an unusable time"),
        (capture(start=-90000, end=-89000), "not from the time of this run"),
        (capture(start=300, end=2200), "not from the time of this run"),
    ],
)
def test_a_capture_that_cannot_be_placed_is_left_out_and_named(desk, files, problem):
    write_run(desk.dir / "bga", files)
    write_run(desk.dir / "bga-good", capture())
    assert desk.walk().captures == 2
    build, problems = desk.normalized()
    assert [c["path"] for c in build["captures"]] == ["bga-good/run-context.json"]
    (line,) = problems
    assert "build 7001: bga capture bga/run-context.json left out" in line and problem in line


def test_a_clock_a_little_off_still_belongs_to_the_run(desk):
    write_run(desk.dir / "bga", capture(start=-200, end=2000))
    desk.walk()
    assert seconds(desk.normalized()[0]["captures"][0]) == (-200, 2000)


def test_unreadable_captures_are_named_and_the_rest_lands(desk, tmp_path):
    write_run(desk.dir / "bga-ok", capture())
    write_run(desk.dir / "bga-cut", capture())
    (desk.dir / "bga-cut" / "trace.json").write_text('{"spans": [')
    write_run(desk.dir / "bga-alone", capture())
    (desk.dir / "bga-alone" / "trace.json").unlink()
    write_run(desk.dir / "bga-shape", (capture()[0], {"tasks": []}))
    write_run(tmp_path / "elsewhere", capture())
    write_run(desk.dir / "bga-link", capture())
    (desk.dir / "bga-link" / "trace.json").unlink()
    (desk.dir / "bga-link" / "trace.json").symlink_to(tmp_path / "elsewhere" / "trace.json")
    write_bundle(desk.dir / "bga-anon" / "b.tar.gz", capture(), {"key_fingerprint": "ab"})
    (desk.dir / "bga-bad").mkdir()
    (desk.dir / "bga-bad" / "b.tar.gz").write_bytes(b"not gzip")
    write_bundle(desk.dir / "bga-short" / "b.tar.gz", capture())
    whole = (desk.dir / "bga-short" / "b.tar.gz").read_bytes()
    (desk.dir / "bga-short" / "b.tar.gz").write_bytes(whole[: len(whole) // 3])
    (desk.dir / "bga-three").mkdir()  # an interrupted copy
    (desk.dir / "bga-three" / "b.tar.gz").write_bytes(whole[:3])
    (desk.dir / "bga-pax").mkdir()
    with tarfile.open(desk.dir / "bga-pax" / "b.tar.gz", "w:gz") as archive:
        info = tarfile.TarInfo("bundle.json")
        info.pax_headers = {"GNU.sparse.realsize": "many"}
        archive.addfile(info)
    (desk.dir / "bga-ok" / "notes.txt").write_text("x")
    summary = desk.walk("bga-*/[!t]*")
    assert summary.captures == 1
    text = {p.split("bga capture ")[1].split(": ")[0]: p for p in summary.problems}
    for name, part in {
        "bga-cut/run-context.json": "trace.json is not JSON",
        "bga-alone/run-context.json": "no trace.json beside it",
        "bga-shape/run-context.json": "no list of spans",
        "bga-link/run-context.json": "links outside",
        "bga-anon/b.tar.gz": "anonymized",
        "bga-bad/b.tar.gz": "not a readable bundle",
        "bga-short/b.tar.gz": "bundle",
        "bga-three/b.tar.gz": "not a readable bundle",
        "bga-pax/b.tar.gz": "not a readable bundle",
        "bga-ok/notes.txt": "neither run-context.json nor",
    }.items():
        assert part in text.pop(name)
    assert text == {}
    assert len(desk.normalized("bga-*/[!t]*")[0]["captures"]) == 1


@pytest.mark.parametrize(
    "old, new",
    [
        ('"aarch64"', '"M\\udcfcnchen"'),  # a Latin-1 CI variable, as bga writes it
        ('"queue_wait_us": 300000000', '"queue_wait_us": NaN'),
        ('"queue_wait_us": 300000000', '"queue_wait_us": 1e999'),
        ('"queue_wait_us": 300000000', '"queue_wait_us": ' + "9" * 5000),
    ],
)
def test_a_value_the_store_refuses_costs_only_its_own_capture(desk, old, new):
    write_run(desk.dir / "bga-ok", capture())
    write_run(desk.dir / "bga-bad", capture())
    path = desk.dir / "bga-bad" / "run-context.json"
    text = path.read_text()
    assert old in text
    path.write_text(text.replace(old, new))
    summary = desk.walk()
    assert summary.captures == 1
    (problem,) = summary.problems
    assert "bga capture bga-bad/run-context.json" in problem
    assert len(desk.normalized()[0]["captures"]) == 1


def test_a_capture_over_the_size_limit_is_named(desk, monkeypatch):
    monkeypatch.setattr(bga, "_MAX_BYTES", 100)
    write_run(desk.dir / "bga", capture())
    write_bundle(desk.dir / "bga" / "x.tar.gz", capture())
    summary = desk.walk("bga/[rx]*")
    assert summary.captures == 0 and len(summary.problems) == 2
    assert all("is over" in problem for problem in summary.problems)


def test_pulls_retries_and_a_pinned_jobserver(desk):
    retry = span("a.bst", "BUILD", 450, 500)
    retry["task_key"] = "a.bst|BUILD|BUILD|1"
    first = span("a.bst", "BUILD", 400, 440, "FAILURE")
    spans = [span("a.bst", "PULL", 300, 400), first, retry]
    clock = {"start_us": us(300), "end_us": us(500), "start_us_source": "operator_declared"}
    jobserver = {"mode": "n", "ceiling": 16, "auth": "fifo"}
    write_run(desk.dir / "bga", capture(spans=spans, wall_clock=clock, jobserver=jobserver))
    desk.walk()
    build, _ = desk.normalized()
    assert phases(build) == [
        ("fetch", 300, 400),
        ("build", 400, 440),
        ("other", 440, 450),
        ("build", 450, 500),
    ]
    assert build["captures"][0]["longest"] == [{"element": "a.bst", "duration_s": 90.0}]
    assert build["captures"][0]["jobserver"] == "16"
    assert b"fifo" not in desk.payloads()[0].body


def test_facts_bga_did_not_record_stay_absent(desk):
    context, trace = capture()
    for key in ("queue_seam", "queue_summary", "build_outcome", "build_class", "jobserver"):
        del context[key]
    write_run(desk.dir / "bga", (context, trace))
    desk.walk()
    (found,) = desk.normalized()[0]["captures"]
    assert set(found) == {"path", "started_at", "finished_at", "phases", "longest"}


def test_a_scheduler_pause_does_not_cut_a_phase():
    context, trace = capture(
        spans=[
            span("a.bst", "BUILD", 300, 400),
            span("b.bst", "BUILD", 400.4, 500),
            span("c.bst", "BUILD", 503, 1000),  # its end is past the wall clock
        ]
    )
    rows = [[s["task_key"], s["ts_us"], s["dur_us"], s["status"]] for s in trace["spans"]]
    found = bga.parse("x", {"context": context, "spans": rows})
    assert [(k, (a - us(0)) / S, (b - us(0)) / S) for k, a, b in found.phases] == [
        ("build", 300, 500),
        ("other", 500, 503),
        ("build", 503, 900),
    ]


@pytest.mark.parametrize("glob", ["", "/abs", "../x", 5, "."])
def test_a_bad_glob_is_refused_before_landing(tmp_path, glob):
    tool = {"name": "b", "glob": "*.log", "start": "(?P<ts>x)", "finish": "(?P<ts>x)"}
    path = tmp_path / "rules.json"
    path.write_text(json.dumps({"zone": "UTC", "tools": [tool], "bga_glob": glob}))
    with pytest.raises(landing.SettingsError):
        landing.read_log_rules(path)


# ------------------------------------------------------------------ input file and trace


def drawn(data, mode="calendar"):
    """(lane, slice) pairs of the BuildStream lanes."""
    events = perfetto.export(compute(model.load(data)), mode)["traceEvents"]
    names = {e["tid"]: e["args"]["name"] for e in events if e["name"] == "thread_name"}
    return [
        (names[e["tid"]], e) for e in events if e["ph"] == "X" and e["cat"] in ("bst", "bst_phase")
    ]


def scenario():
    return json.loads(SCENARIO.read_text())


@pytest.mark.parametrize("mode", perfetto.MODES)
def test_the_trace_shows_the_capture_beside_its_build(mode):
    data = scenario()
    slices = drawn(data, mode)
    assert {lane for lane, _ in slices} == {"WI 340 · CI wi-340 · BuildStream"}
    (whole, *parts) = [event for _, event in slices]
    shift = model.parse_time("2026-11-02T09:00:00Z", "") if mode == "aligned" else 0
    assert whole["name"] == "bst build 34001"
    assert whole["ts"] == model.parse_time("2026-11-03T10:35:00Z", "") - shift
    assert [(p["name"], p["dur"] // (60 * S)) for p in parts] == [
        ("other", 1),
        ("fetch", 4),
        ("build", 40),
        ("push", 5),
    ]
    assert sum(p["dur"] for p in parts) == whole["dur"] == 50 * 60 * S
    args = whole["args"]
    assert (args["build_s"], args["fetch_s"], args["built"], args["cached"]) == (2400, 240, 12, 240)
    assert args["longest"] == ["kernel.bst 1500 s", "base/libc.bst 420.5 s"]


@pytest.mark.parametrize("tier", ["restricted", None])
def test_element_names_show_only_for_an_open_item(tier):
    data = scenario()
    data["work_items"][0]["tier"] = tier
    text = perfetto.dumps(compute(model.load(data)))
    assert "bst build 34001" in text and "kernel.bst" not in text


def test_a_capture_changes_no_span():
    data = scenario()
    with_capture = compute(model.load(data))[0]
    del data["topics"][0]["builds"][0]["captures"]
    without = compute(model.load(data))[0]
    assert with_capture.spans == without.spans and with_capture.metrics == without.metrics
    assert drawn(data) == []


def test_overlapping_captures_get_their_own_lanes():
    data = scenario()
    captures = data["topics"][0]["builds"][0]["captures"]
    captures.append({**captures[0], "path": "bga-arm/run-context.json"})
    assert {lane for lane, _ in drawn(data)} == {
        "WI 340 · CI wi-340 · BuildStream",
        "WI 340 · CI wi-340 · BuildStream #2",
    }


def test_captures_that_follow_each_other_share_a_lane():
    data = scenario()
    captures = data["topics"][0]["builds"][0]["captures"]
    later = {"started_at": "2026-11-03T11:25:00Z", "finished_at": "2026-11-03T11:30:00Z"}
    phase = {"kind": "build", **later}
    captures.append({**captures[0], **later, "path": "second", "phases": [phase]})
    assert {lane for lane, _ in drawn(data)} == {"WI 340 · CI wi-340 · BuildStream"}


def test_csv_and_report_are_the_same_with_and_without_captures(tmp_path, capsys):
    data = scenario()
    paths = [tmp_path / "with.json", tmp_path / "without.json"]
    paths[0].write_text(json.dumps(data))
    del data["topics"][0]["builds"][0]["captures"]
    paths[1].write_text(json.dumps(data))
    for command in ("spans", "report"):
        printed = []
        for path in paths:
            assert cli.main([command, str(path)]) == 0
            printed.append(capsys.readouterr().out)
        assert printed[0] == printed[1] != ""


def test_an_aligned_capture_is_clipped_at_the_cycle_start():
    data = scenario()
    data["work_items"][0]["states"][1]["at"] = "2026-11-03T10:38:00Z"
    (whole, *parts) = [event for _, event in drawn(data, "aligned")]
    assert whole["ts"] == 0 and whole["args"]["clipped"] is True
    assert [(p["name"], p["ts"], p["dur"] // (60 * S)) for p in parts][0] == ("fetch", 0, 2)
    assert sum(p["dur"] for p in parts) == whole["dur"]


@pytest.mark.parametrize(
    "change, message",
    [
        ({"path": None}, r"captures\[0\]\.path"),
        ({"started_at": "2026-11-03T10:35:00"}, "time zone"),
        ({"finished_at": "2026-11-03T11:26:00Z"}, "phases must run"),
        ({"phases": []}, "phases must run"),
        ({"phases": [{"kind": "test"}]}, r"phases\[0\]\.kind"),
        ({"longest": [{"element": 1}]}, r"longest\[0\]\.element"),
        ({"longest": [{"element": "a", "duration_s": -1}]}, r"longest\[0\]\.duration_s"),
        ({"queue_wait_s": "5"}, "queue_wait_s"),
        ({"built": True}, "built"),
        ({"interrupted": 0}, "interrupted"),
        ({"jobserver": 4}, "jobserver"),
    ],
)
def test_a_malformed_capture_is_refused_with_its_path(change, message):
    data = scenario()
    data["topics"][0]["builds"][0]["captures"][0].update(change)
    with pytest.raises(model.InputError, match=message):
        model.load(data)


def test_a_gap_between_phases_is_refused():
    data = scenario()
    del data["topics"][0]["builds"][0]["captures"][0]["phases"][1]
    with pytest.raises(model.InputError, match="without a gap"):
        model.load(data)
