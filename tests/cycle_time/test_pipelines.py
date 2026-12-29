"""Pipeline runs and build logs: landing, classification by definition, log-refined times."""

import hashlib
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from urllib.parse import unquote

import pytest

from workflow_automations.cycle_time.ingest import logs, pipelines
from workflow_automations.cycle_time.ingest.logs import LogRules, LogRulesError
from workflow_automations.cycle_time.ingest.pipelines import DefinitionMap, IngestError
from workflow_automations.cycle_time.store import LandingStore

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)

KINDS = DefinitionMap.from_mapping(
    {"10": "review", "11": "review-devel", "12": "nightly", "guard-main": "guard"}
)

RULES = LogRules.from_mapping(
    {
        "zone": "Europe/Berlin",
        "dir_template": "{definition}/{build_number}",
        "manifest_glob": "manifest*.json",
        "head": 2,
        "tail": 2,
        "tools": [
            {
                "name": "build",
                "glob": "build*.log",
                "start": r"^\[(?P<ts>[^\]]+)\] build started",
                "finish": r"^\[(?P<ts>[^\]]+)\] build finished",
            },
            {
                "name": "test",
                "glob": "tests/*.log",
                "start": r"^(?P<ts>\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}:\d{2}) START",
                "finish": r"^(?P<ts>\d{2}\.\d{2}\.\d{4} \d{2}:\d{2}:\d{2}) END",
                "time_format": "%d.%m.%Y %H:%M:%S",
            },
        ],
    }
)


class Clock:
    def __init__(self):
        self.now = T0 + timedelta(days=1)

    def __call__(self):
        self.now += timedelta(seconds=1)
        return self.now


class Model:
    """Stands in for an azure-devops SDK model: serializes to REST JSON."""

    def __init__(self, data):
        self.data = data

    def serialize(self, keep_readonly=False):
        assert keep_readonly, "readonly attributes such as times must be kept"
        return dict(self.data)


class FakeBuildClient:
    """``get_builds`` as azure-devops 7.x has it: a plain list, oldest queue time first,
    at most ``top`` runs (or the server's own ``cap``), with no continuation token."""

    def __init__(self, runs, cap=None):
        self.runs = runs
        self.cap = cap
        self.calls = []

    def get_builds(self, project, *, min_time, top, max_time=None, **kwargs):
        self.calls.append((project, {"min_time": min_time, "top": top, **kwargs}))
        found = sorted(
            (pipelines.parse_time(r["queueTime"], "queueTime"), i, r)
            for i, r in enumerate(self.runs)
        )
        page = [r for at, _, r in found if at >= min_time and (max_time is None or at <= max_time)]
        return [Model(r) for r in page[: min(top, self.cap or top)]]


def iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


def run_json(build_id, definition_id, name, number, *, minutes=0, topic="feature-x", **extra):
    queued = T0 + timedelta(minutes=minutes)
    data = {
        "id": build_id,
        "buildNumber": number,
        "definition": {"id": definition_id, "name": name},
        "status": "completed",
        "result": "succeeded",
        "queueTime": iso(queued),
        "startTime": iso(queued + timedelta(minutes=2)),
        "finishTime": iso(queued + timedelta(minutes=30)),
        "templateParameters": {"topic": topic} if topic else {},
    }
    data.update(extra)
    return data


@pytest.fixture
def store(tmp_path):
    with LandingStore.create(tmp_path / "landing.sqlite", clock=Clock()) as landing:
        yield landing


def land(store, *runs):
    client = FakeBuildClient(runs)
    return pipelines.land_runs(store, client, "Platform", min_time=T0 - timedelta(days=365))


def write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(text if isinstance(text, bytes) else text.encode())
    return path


def walk_and_read(store, share, definitions=KINDS):
    runs, _ = pipelines.read_runs(store, definitions)
    summary = logs.land_logs(store, share, RULES, runs)
    return summary, pipelines.read_builds(store, definitions, RULES)


def by_id(report):
    return {build.run.id: build for build in report.builds}


# --- fetching and landing runs -------------------------------------------------


def test_land_runs_pages_and_lands_rest_json(store):
    first = run_json(1, 10, "review", "1.2.999.1")
    second = run_json(2, 12, "nightly", "1.2.3.4", queueTime="2026-12-01T09:00:00.1234567Z")
    client = FakeBuildClient([first, second])
    assert pipelines.land_runs(store, client, "Platform", min_time=T0, definitions=[12, 10]) == 2
    project, call = client.calls[0]
    assert project == "Platform"
    assert call["definitions"] == [10, 12]
    assert call["query_order"] == "queueTimeAscending"
    (info,) = store.runs(pipelines.SOURCE)
    assert info.params["min_time"] == "2026-12-01T09:00:00.000000Z"
    assert [r.json() for r in store.latest(pipelines.SOURCE, "build")] == [first, second]
    # ADO's seventh fractional digit does not break parsing.
    runs, _ = pipelines.read_runs(store, KINDS)
    assert runs[1].queued_at == datetime(2026, 12, 1, 9, 0, 0, 123456, tzinfo=UTC)


@pytest.mark.parametrize("cap", [None, 100, 150])
def test_every_page_is_read_when_runs_share_queue_times(monkeypatch, cap):
    monkeypatch.setattr(pipelines, "PAGE_SIZE", 200)
    # 700 runs, ten per minute at the same instant, so pages end inside a group.
    runs = [run_json(i, 10, "review", str(i), minutes=i // 10) for i in range(1, 701)]
    client = FakeBuildClient(runs, cap)
    fetched = pipelines.fetch_runs(client, "P", min_time=T0)
    assert [r["id"] for r in fetched] == list(range(1, 701))
    assert len(client.calls) > 4


def test_more_runs_at_one_instant_than_a_page_are_refused():
    runs = [run_json(i, 10, "review", str(i)) for i in range(1, 151)]
    with pytest.raises(IngestError, match="full page"):
        pipelines.fetch_runs(FakeBuildClient(runs, cap=100), "P", min_time=T0)
    # A burst that fits its page is the end of the list, not a cut.
    early = [run_json(1000 + i, 10, "review", "e", minutes=-60) for i in range(200)]
    client = FakeBuildClient(early + runs)
    start = T0 - timedelta(days=1)
    assert len(pipelines.fetch_runs(client, "P", min_time=start)) == 350


def test_the_real_sdk_client_is_read_to_the_end(monkeypatch):
    # The SDK drops the continuation token its server sends; a fake can get that wrong.
    build = pytest.importorskip("azure.devops.released.build")
    runs = [run_json(i, 10, "review", str(i), minutes=i) for i in range(1, 6)]

    class Reply:
        headers = {"x-ms-continuationtoken": "next", "transfer-encoding": "chunked"}

        def __init__(self, page):
            self.page = page

        def json(self):
            return {"count": len(self.page), "value": self.page}

    def send(self, query_parameters, **kwargs):
        since = pipelines.parse_time(unquote(query_parameters["minTime"]), "minTime")
        left = [r for r in runs if pipelines.parse_time(r["queueTime"], "q") >= since]
        return Reply(left[:2])

    monkeypatch.setattr(build.BuildClient, "_send", send)
    client = build.BuildClient("https://ado.example.test/coll")
    fetched = pipelines.fetch_runs(client, "P", min_time=T0)
    assert [r["id"] for r in fetched] == [1, 2, 3, 4, 5]
    assert fetched[0]["definition"]["name"] == "review" and fetched[0]["queueTime"]


def test_unusable_responses_are_refused():
    class Odd:
        def __init__(self, response):
            self.response = response

        def get_builds(self, project, **kwargs):
            return self.response

    with pytest.raises(IngestError, match="not a page"):
        pipelines.fetch_runs(Odd({"count": 1}), "P", min_time=T0)
    with pytest.raises(IngestError, match="integer id"):
        pipelines.fetch_runs(Odd([{"id": "1"}]), "P", min_time=T0)
    with pytest.raises(IngestError, match="no queueTime"):
        pipelines.fetch_runs(Odd([{"id": 1}]), "P", min_time=T0)
    with pytest.raises(IngestError, match="non-empty"):
        pipelines.fetch_runs(Odd([]), "P", min_time=T0, definitions=[])


def test_naive_time_is_refused_before_any_request(store):
    client = FakeBuildClient([])
    with pytest.raises(ValueError, match="time zone"):
        pipelines.fetch_runs(client, "P", min_time=datetime(2026, 12, 1))
    assert client.calls == []


def test_failed_fetch_lands_nothing(store):
    class Broken:
        def get_builds(self, project, **kwargs):
            raise ConnectionError("ADO down")

    with pytest.raises(ConnectionError):
        pipelines.land_runs(store, Broken(), "P", min_time=T0)
    assert store.runs() == []


# --- classification ---------------------------------------------------------------


def test_kind_comes_from_definition_never_from_version_digits(store):
    land(
        store,
        run_json(1, 10, "review", "5.1.999.7"),
        run_json(2, 11, "review-devel", "5.1.999.8"),
        run_json(3, 12, "nightly", "5.1.0.9"),
        run_json(4, 77, "guard-main", "5.1.999.10"),
        run_json(5, 99, "experiment", "5.1.999.11"),
        run_json(6, 99, "experiment", "5.1.999.12"),
    )
    report = pipelines.read_builds(store, KINDS)
    builds = by_id(report)
    assert {i: (b.run.kind, b.run.gate) for i, b in builds.items()} == {
        1: ("review", True),
        2: ("review-devel", False),
        3: ("nightly", False),
        4: ("guard", False),  # matched by name: no ID entry for 77
        5: (None, False),
        6: (None, False),
    }
    assert report.unmapped == [pipelines.Unmapped(99, "experiment", 2)]
    assert "unmapped_definition" in builds[5].flags
    assert any("experiment" in problem and "2 runs" in problem for problem in report.problems)


def test_definition_id_wins_over_name():
    kinds = DefinitionMap.from_mapping({10: "review", "nightly": "nightly"})
    assert kinds.classify(10, "nightly") == "review"
    assert kinds.classify(11, "nightly") == "nightly"
    with pytest.raises(IngestError, match="kind"):
        DefinitionMap.from_mapping({"10": "release"})


def test_topic_outcome_and_running_run(store):
    land(
        store,
        run_json(1, 10, "review", "1", topic=None, parameters=json.dumps({"topic": "fix-y"})),
        run_json(2, 10, "review", "2", topic=None),
        run_json(3, 10, "review", "3", result="partiallySucceeded"),
        run_json(4, 10, "review", "4", result=None, status="inProgress", finishTime=None),
    )
    builds = by_id(pipelines.read_builds(store, KINDS))
    assert builds[1].run.topic == "fix-y"
    assert builds[2].run.topic is None and "no_topic" in builds[2].flags
    assert builds[3].run.outcome == "fail"
    assert builds[4].run.outcome is None and builds[4].finished_at is None


def test_later_fetch_of_a_finished_run_wins(store):
    land(store, run_json(1, 10, "review", "1", result=None, finishTime=None))
    land(store, run_json(1, 10, "review", "1"))
    (build,) = pipelines.read_builds(store, KINDS).builds
    assert build.run.outcome == "pass"
    assert len(store.history(pipelines.SOURCE, "build", 1)) == 2


# --- logs -------------------------------------------------------------------------


def test_log_times_refine_pipeline_times_with_zone_source(store, tmp_path):
    share = tmp_path / "share"
    land(store, run_json(1, 10, "review", "5.1.999.7"))
    run_dir = share / "review" / "5.1.999.7"
    write(
        run_dir / "build.log",
        "header\n"
        "[2026-12-01T09:03:10.5+00:00] build started\n"
        "compiling\n" * 50 + "[2026-12-01T09:20:00Z] build finished\n",
    )
    # No zone in this tool's lines: read as Berlin time (UTC+1 in December).
    write(run_dir / "tests" / "unit.log", "01.12.2026 10:21:00 START\n01.12.2026 10:31:30 END\n")
    summary, report = walk_and_read(store, share)
    assert summary.excerpts == 2 and summary.missing_dirs == []
    (build,) = report.builds
    assert build.started_at == datetime(2026, 12, 1, 9, 3, 10, 500000, tzinfo=UTC)
    assert build.finished_at.astimezone(UTC) == datetime(2026, 12, 1, 9, 31, 30, tzinfo=UTC)
    assert (build.started_source, build.finished_source, build.ts_source) == ("log",) * 3
    assert (build.started_tz, build.finished_tz) == ("explicit", "inferred")
    assert build.queued_at == T0  # only the pipeline knows the queue time
    tools = {t.tool: t for t in build.tools}
    assert (tools["build"].started_tz, tools["build"].finished_tz) == ("explicit", "explicit")
    assert (tools["test"].started_tz, tools["test"].finished_tz) == ("inferred", "inferred")
    assert tools["test"].path == "tests/unit.log"
    assert "tz_inferred" in build.flags


def test_missing_directory_falls_back_to_pipeline(store, tmp_path):
    land(store, run_json(1, 10, "review", "1"), run_json(2, 10, "review", "2"))
    runs, _ = pipelines.read_runs(store, KINDS)
    summary = logs.land_logs(store, tmp_path / "share", RULES, runs[:1])
    assert summary.missing_dirs == [1]
    builds = by_id(pipelines.read_builds(store, KINDS, RULES))
    missing = builds[1]
    assert missing.started_at == T0 + timedelta(minutes=2)
    assert missing.finished_at == T0 + timedelta(minutes=30)
    assert missing.ts_source == "ado_pipeline"
    assert (missing.started_tz, missing.finished_tz) == (None, None)
    assert "log_dir_missing" in missing.flags
    assert "logs_not_walked" in builds[2].flags


def test_one_side_from_logs_is_mixed(store, tmp_path):
    share = tmp_path / "share"
    land(store, run_json(1, 10, "review", "1"))
    write(share / "review" / "1" / "build.log", "[2026-12-01T09:05:00Z] build started\n")
    _, report = walk_and_read(store, share)
    (build,) = report.builds
    assert (build.started_source, build.finished_source) == ("log", "ado_pipeline")
    assert build.ts_source == "mixed"
    assert any("no build finish line" in p for p in report.problems)


def test_excerpt_keeps_head_tail_and_matching_lines_with_file_hash(store, tmp_path):
    share = tmp_path / "share"
    land(store, run_json(1, 10, "review", "1"))
    body = (
        ["line 1", "line 2"]
        + [f"noise {i}" for i in range(3, 100)]
        + ["[2026-12-01 10:00:00] build started"]
        + [f"noise {i}" for i in range(101, 200)]
        + ["bad BYTE byte", "last line"]
    )
    # Logs are not always UTF-8: an invalid byte must not break the excerpt.
    raw = ("\n".join(body) + "\n").encode().replace(b"BYTE", b"\xff")
    path = write(share / "review" / "1" / "build.log", raw)
    walk_and_read(store, share)
    (record,) = store.latest(logs.SOURCE, logs.EXCERPT_KIND)
    assert record.object_id == "1/build.log"
    numbers = [n for n, _ in record.json()["lines"]]
    assert numbers == [1, 2, 100, 200, 201]
    assert record.json()["lines"][3][1] == "bad \ufffd byte"
    assert record.meta == {
        "path": "build.log",
        "tool": "build",
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "size": len(path.read_bytes()),
        "line_count": 201,
    }


def test_rewalk_of_unchanged_share_adds_no_payload(store, tmp_path):
    share = tmp_path / "share"
    land(store, run_json(1, 12, "nightly", "1"))
    write(share / "nightly" / "1" / "build.log", "[2026-12-01T09:05:00Z] build started\n")
    write(share / "nightly" / "1" / "manifest.json", '{"repos": []}')
    walk_and_read(store, share)
    with store.snapshot():
        before = store._db.execute("SELECT COUNT(*) FROM payload").fetchone()[0]
    walk_and_read(store, share)
    with store.snapshot():
        after = store._db.execute("SELECT COUNT(*) FROM payload").fetchone()[0]
    assert before == after
    assert len(store.history(logs.SOURCE, logs.EXCERPT_KIND, "1/build.log")) == 2


# --- manifests --------------------------------------------------------------------


def test_nightly_manifest_is_stored_byte_for_byte(store, tmp_path):
    share = tmp_path / "share"
    land(
        store,
        run_json(1, 12, "nightly", "5.1.0.9"),
        run_json(2, 10, "review", "5.1.999.7"),
        run_json(3, 12, "nightly", "5.1.0.10"),
    )
    manifest = b'{ "repos": {"os": "abc123"},\r\n  "artifacts": [ "img" ] }  \n'
    write(share / "nightly" / "5.1.0.9" / "manifest.json", manifest)
    write(share / "review" / "5.1.999.7" / "manifest.json", b"{}")
    (share / "nightly" / "5.1.0.10").mkdir(parents=True)
    summary, _ = walk_and_read(store, share)
    assert summary.manifests == 1
    assert summary.missing_manifests == [3]
    (record,) = store.latest(logs.SOURCE, logs.MANIFEST_KIND)
    assert record.object_id == "1/manifest.json"
    assert record.body == manifest
    assert record.content_type == "application/json"
    (listing,) = [r for r in store.latest(logs.SOURCE, logs.DIR_KIND) if r.object_id == "1"]
    assert listing.json()["manifests"][0]["path"] == "manifest.json"


# --- safety and rules ---------------------------------------------------------------


def test_directory_template_cannot_leave_the_share(store, tmp_path):
    land(store, run_json(1, 10, "review", "../../etc"))
    runs, _ = pipelines.read_runs(store, KINDS)
    with pytest.raises(LogRulesError, match="below the share root"):
        logs.land_logs(store, tmp_path / "share", RULES, runs)
    assert store.runs(logs.SOURCE) == []


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_link_out_of_the_run_directory_is_skipped(store, tmp_path):
    share = tmp_path / "share"
    secret = write(tmp_path / "elsewhere" / "build-secret.log", "secret\n")
    land(store, run_json(1, 10, "review", "1"))
    (share / "review" / "1").mkdir(parents=True)
    os.symlink(secret, share / "review" / "1" / "build-link.log")
    summary, _ = walk_and_read(store, share)
    assert summary.excerpts == 0
    assert any("links outside" in problem for problem in summary.problems)


def test_file_matching_two_tools_is_kept_once(store, tmp_path):
    rules = LogRules(
        tools=(
            *RULES.tools,
            logs.ToolRule.from_mapping(
                {"name": "all", "glob": "*.log", "start": "(?P<ts>x)", "finish": "(?P<ts>y)"}
            ),
        ),
        zone="UTC",
        dir_template="{id}",
    )
    land(store, run_json(1, 10, "review", "1"))
    write(tmp_path / "share" / "1" / "build.log", "x\n")
    runs, _ = pipelines.read_runs(store, KINDS)
    summary = logs.land_logs(store, tmp_path / "share", rules, runs)
    assert summary.excerpts == 1
    assert any("kept for build" in problem for problem in summary.problems)


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"zone": "Mars/Olympus"}, "IANA"),
        ({"tools": []}, "tools"),
        ({"tools": [{"name": "b", "glob": "*.log", "start": "x", "finish": "(?P<ts>y)"}]}, "ts"),
        (
            {
                "tools": [
                    {"name": "b", "glob": "../*.log", "start": "(?P<ts>x)", "finish": "(?P<ts>y)"}
                ]
            },
            "inside",
        ),
        ({"head": -1}, "negative"),
    ],
)
def test_bad_rules_are_refused(change, message):
    data = {
        "zone": "UTC",
        "tools": [{"name": "b", "glob": "*.log", "start": "(?P<ts>x)", "finish": "(?P<ts>y)"}],
        **change,
    }
    with pytest.raises(LogRulesError, match=message):
        LogRules.from_mapping(data)


# --- review round: expiry, DST, unlocatable runs ---------------------------------------


def test_logs_survive_share_expiry(store, tmp_path):
    share = tmp_path / "share"
    land(store, run_json(1, 10, "review", "1"), run_json(2, 10, "review", "2"))
    write(
        share / "review" / "1" / "build.log",
        "[2026-12-01T09:03:00Z] build started\n[2026-12-01T09:20:00Z] build finished\n",
    )
    write(share / "review" / "2" / "build.log", "[2026-12-01T09:04:00Z] build started\n")
    write(
        share / "review" / "2" / "tests" / "unit.log",
        "01.12.2026 10:05:00 START\n01.12.2026 10:25:00 END\n",
    )
    walk_and_read(store, share)
    # Retention removes run 1's directory and run 2's test log; a later walk sees that.
    (share / "review" / "1" / "build.log").unlink()
    (share / "review" / "1").rmdir()
    (share / "review" / "2" / "tests" / "unit.log").unlink()
    summary, report = walk_and_read(store, share)
    assert summary.missing_dirs == [1]
    builds = by_id(report)
    assert builds[1].ts_source == "log"
    assert builds[1].finished_at == datetime(2026, 12, 1, 9, 20, tzinfo=UTC)
    assert "logs_expired" in builds[1].flags and "log_dir_missing" not in builds[1].flags
    assert builds[2].finished_at == datetime(2026, 12, 1, 9, 25, tzinfo=UTC)
    assert "logs_expired" in builds[2].flags
    # Reading as of the first walk shows nothing expired yet.
    first_walk = store.runs(logs.SOURCE)[0].started_at
    early = by_id(pipelines.read_builds(store, KINDS, RULES, as_of=first_walk))
    assert "logs_expired" not in early[1].flags


def test_changed_log_counts_in_its_latest_form(store, tmp_path):
    share = tmp_path / "share"
    land(store, run_json(1, 10, "review", "1"))
    log = write(share / "review" / "1" / "build.log", "[2026-12-01T09:03:00Z] build started\n")
    walk_and_read(store, share)
    write(log, "[2026-12-01T09:03:00Z] build started\n[2026-12-01T09:21:00Z] build finished\n")
    _, report = walk_and_read(store, share)
    (build,) = report.builds
    assert build.finished_source == "log" and "logs_expired" not in build.flags
    assert len(store.history(logs.SOURCE, logs.EXCERPT_KIND, "1/build.log")) == 2


def test_inferred_times_are_utc_across_dst_and_flag_gaps_and_folds(store, tmp_path):
    share = tmp_path / "share"
    autumn = run_json(
        1,
        10,
        "review",
        "1",
        queueTime="2026-10-24T22:00:00Z",
        startTime="2026-10-24T22:05:00Z",
        finishTime="2026-10-25T03:00:00Z",
    )
    spring = run_json(
        2,
        10,
        "review",
        "2",
        queueTime="2026-03-28T23:00:00Z",
        startTime="2026-03-28T23:05:00Z",
        finishTime="2026-03-29T03:00:00Z",
    )
    land(store, autumn, spring)
    # Berlin leaves summer time at 03:00 on 25 Oct 2026: 01:30 local is 23:30Z.
    write(
        share / "review" / "1" / "tests" / "unit.log",
        "25.10.2026 01:30:00 START\n25.10.2026 03:30:00 END\n",
    )
    write(
        share / "review" / "2" / "tests" / "unit.log",
        "29.03.2026 02:30:00 START\n29.03.2026 03:30:00 END\n",
    )
    write(share / "review" / "1" / "build.log", "[25.10.2026 02:30:00] build started\n")
    _, report = walk_and_read(store, share)
    builds = by_id(report)
    test = {t.tool: t for t in builds[1].tools}["test"]
    assert test.started_at.utcoffset() == timedelta(0)
    assert test.finished_at - test.started_at == timedelta(hours=3)
    assert any("is nonexistent in Europe/Berlin" in p for p in report.problems)
    # The build tool's line is not ISO 8601: reported, not raised.
    assert any("unreadable time" in p for p in report.problems)


def test_explicit_zone_through_strptime():
    rule = logs.ToolRule.from_mapping(
        {
            "name": "t",
            "glob": "*.log",
            "start": "(?P<ts>.+)",
            "finish": "(?P<ts>.+)",
            "time_format": "%Y-%m-%d %H:%M:%S %z",
        }
    )
    value, source, note = logs.parse_log_time(
        "2026-07-01 12:00:00 +0300", rule, logs.ZoneInfo("Europe/Berlin")
    )
    assert (value, source, note) == (datetime(2026, 7, 1, 9, tzinfo=UTC), "explicit", None)


@pytest.mark.parametrize("number", ["", "."])
def test_run_with_empty_template_field_is_not_walked(store, tmp_path, number):
    share = tmp_path / "share"
    land(store, run_json(1, 10, "review", number))
    write(share / "review" / "build.log", "[2026-12-01T09:03:00Z] build started\n")
    summary, report = walk_and_read(store, share)
    assert summary.excerpts == 0 and any("is empty or a dot" in p for p in summary.problems)
    assert "logs_not_walked" in report.builds[0].flags


@pytest.mark.skipif(not hasattr(os, "symlink"), reason="needs symlinks")
def test_run_directory_linked_outside_the_share_is_refused(store, tmp_path):
    share = tmp_path / "share"
    outside = tmp_path / "elsewhere"
    write(outside / "build.log", "[2026-12-01T09:03:00Z] build started\n")
    (share / "review").mkdir(parents=True)
    os.symlink(outside, share / "review" / "1")
    land(store, run_json(1, 10, "review", "1"))
    summary, _ = walk_and_read(store, share)
    assert summary.excerpts == 0
    assert any("outside the share" in p for p in summary.problems)


def test_bad_parameters_flag_one_run_only(store):
    land(
        store,
        run_json(1, 10, "review", "1", topic=None, parameters="{not json"),
        run_json(2, 10, "review", "2"),
    )
    report = pipelines.read_builds(store, KINDS)
    builds = by_id(report)
    assert "bad_payload" in builds[1].flags and builds[1].run.topic is None
    assert builds[2].flags == ()
    assert any("parameters is not JSON" in p for p in report.problems)


def test_log_time_outside_the_pipeline_window_is_flagged(store, tmp_path):
    share = tmp_path / "share"
    land(store, run_json(1, 10, "review", "1"), run_json(2, 10, "review", "2"))
    # A log that is really UTC read as Berlin time lands an hour before the queue time.
    write(share / "review" / "1" / "tests" / "unit.log", "01.12.2026 09:03:00 START\n")
    write(share / "review" / "2" / "build.log", "noise only\n")
    _, report = walk_and_read(store, share)
    builds = by_id(report)
    assert "log_outside_pipeline_window" in builds[1].flags
    assert "no_log_times" in builds[2].flags
    assert builds[2].ts_source == "ado_pipeline"


def narrowed(rules, tool, glob):
    tools = tuple(
        logs.ToolRule(t.name, glob, t.start, t.finish, t.time_format) if t.name == tool else t
        for t in rules.tools
    )
    return LogRules(tools, rules.zone, rules.dir_template, rules.manifest_glob, 2, 2)


def test_narrowed_glob_drops_files_instead_of_keeping_them_as_expired(store, tmp_path):
    share = tmp_path / "share"
    land(store, run_json(1, 10, "review", "1"))
    write(share / "review" / "1" / "build.log", "[2026-12-01T09:03:00Z] build started\n")
    write(share / "review" / "1" / "build-cache.log", "[2026-11-30T08:00:00Z] build started\n")
    runs, _ = pipelines.read_runs(store, KINDS)
    logs.land_logs(store, share, RULES, runs)
    fixed = narrowed(RULES, "build", "build.log")
    logs.land_logs(store, share, fixed, runs)
    (build,) = pipelines.read_builds(store, KINDS, fixed).builds
    assert build.started_at == datetime(2026, 12, 1, 9, 3, tzinfo=UTC)
    assert "logs_expired" not in build.flags
    assert [t.path for t in build.tools] == ["build.log"]


def test_corrected_directory_template_drops_the_old_directory(store, tmp_path):
    share = tmp_path / "share"
    land(store, run_json(1, 10, "review", "1"))
    write(share / "review" / "1" / "build.log", "[2026-12-01T09:03:00Z] build started\n")
    runs, _ = pipelines.read_runs(store, KINDS)
    logs.land_logs(store, share, RULES, runs)
    moved = LogRules(RULES.tools, RULES.zone, "{id}-missing")
    logs.land_logs(store, share, moved, runs)
    (build,) = pipelines.read_builds(store, KINDS, moved).builds
    assert "log_dir_missing" in build.flags and build.tools == ()


def test_odd_file_names_are_skipped_not_fatal(store, tmp_path):
    share = tmp_path / "share"
    land(store, run_json(1, 10, "review", "1"), run_json(2, 10, "review", "2"))
    write(share / "review" / "1" / "build.log", "[2026-12-01T09:03:00Z] build started\n")
    write(share / "review" / "2" / "tests" / " unit.log", "x\n")
    if sys.platform.startswith("linux"):
        bad = os.fsencode(share / "review" / "2") + b"/build\xff.log"
        with open(bad, "wb") as handle:
            handle.write(b"x\n")
    summary, report = walk_and_read(store, share)
    assert summary.excerpts == 1
    assert any("outer spaces" in p for p in summary.problems)
    if sys.platform.startswith("linux"):
        assert any("not a UTF-8 name" in p for p in summary.problems)
    assert by_id(report)[1].started_source == "log"


def test_ambiguous_autumn_time_takes_the_earlier_instant():
    rule = RULES.tools[1]
    value, source, note = logs.parse_log_time(
        "25.10.2026 02:30:00", rule, logs.ZoneInfo("Europe/Berlin")
    )
    assert (value, source, note) == (
        datetime(2026, 10, 25, 0, 30, tzinfo=UTC),
        "inferred",
        "ambiguous",
    )


def test_log_finish_after_pipeline_finish_is_flagged(store, tmp_path):
    share = tmp_path / "share"
    land(store, run_json(1, 10, "review", "1"))
    write(share / "review" / "1" / "build.log", "[2026-12-01T09:45:00Z] build finished\n")
    _, report = walk_and_read(store, share)
    assert "log_outside_pipeline_window" in report.builds[0].flags


def test_one_fetch_time_per_walk(store, tmp_path):
    share = tmp_path / "share"
    land(store, run_json(1, 10, "review", "1"), run_json(2, 10, "review", "2"))
    write(share / "review" / "1" / "build.log", "x\n")
    walk_and_read(store, share)
    stamps = {r.fetched_at for r in store.latest(logs.SOURCE, logs.DIR_KIND)}
    stamps |= {r.fetched_at for r in store.latest(logs.SOURCE, logs.EXCERPT_KIND)}
    assert len(stamps) == 1
    assert len({r.fetched_at for r in store.latest(pipelines.SOURCE, "build")}) == 1
