"""`cycle-time normalize`: a landed store becomes a linked input file (CT-027)."""

import json
import stat
import sys
from datetime import UTC, datetime, timedelta

import pytest
from test_ado_ingest import UID_SRS, FakeAdo, ch, first, upd
from test_landing import world  # noqa: F401  (fixture)
from test_normalize import REVIEWER, SECRETS, build_run, change, ci_comment, land, msg
from test_pipelines import run_json

from workflow_automations.cycle_time import cli, model, normalizing, trend
from workflow_automations.cycle_time.ingest import ado
from workflow_automations.cycle_time.spans import compute
from workflow_automations.cycle_time.store import LandingStore

HOUR = 3600 * model.SECOND
START = datetime(2026, 12, 29, tzinfo=UTC)


class Clock:
    def __init__(self, now=START):
        self.now = now

    def __call__(self):
        self.now += timedelta(seconds=1)
        return self.now


def task(title):
    return [first("Task", title), upd(2, 2, System__State=ch("Proposed", "Active"))]


CHANGES = [
    change(
        201,
        "login",
        day=2,
        footers=("TFS: #11, #99",),
        messages=[
            ci_comment("c1", "2026-12-02 11:05:00.000000000", "Verified+1\n\nbuild-run-id: 7001")
        ],
    ),
    change(202, "wi-12", day=3),
    change(203, "cleanup", day=4),
]
RUNS = [
    build_run(7001, "login", day=2, queued="10:30:00", finished="11:00:00"),
    build_run(7002, "login", day=2, queued="03:00:00", finished="04:00:00", definition=12),
]


class Desk:
    """A folder with a landed store, and the command run on it."""

    def __init__(self, path):
        self.dir = path
        self.store = path / "landing.sqlite"
        self.out = path / "input.json"
        self.salt = path / "salt"
        self.salt.write_text("synthetic-salt-0123456789\n")
        self.clock = Clock()
        with LandingStore.create(self.store, clock=self.clock) as store:
            client = FakeAdo({i: task(f"Synthetic task {i}") for i in (11, 12, 13)}, {})
            ado.land(store, client, ids=[11, 12, 13])
            land(store, CHANGES, RUNS)

    def run(self, *extra, **changes):
        values = {
            "store": self.store,
            "output": self.out,
            "salt-file": self.salt,
            "definition": "10=review",
        }
        values.update({k.replace("_", "-"): v for k, v in changes.items()})
        flags = [t for k, v in values.items() if v is not None for t in (f"--{k}", str(v))]
        return cli.main(["normalize", *flags, *extra])

    def data(self):
        return json.loads(self.out.read_text(encoding="utf-8"))


@pytest.fixture
def desk(tmp_path):
    return Desk(tmp_path)


# ------------------------------------------------------------------------- linking


def test_work_items_are_linked_to_reviews_and_builds(desk, capsys):
    before = desk.store.read_bytes()
    assert desk.run() == 0
    topics = {t["name"]: t for t in desk.data()["topics"]}
    assert topics["login"]["wi_ids"] == [11, 99]
    assert [b["id"] for b in topics["login"]["builds"]] == [7001]
    assert topics["login"]["builds"][0]["tested"] == {"201": 1}
    assert topics["wi-12"]["links"] == [
        {"wi_id": 12, "link_source": "topic_name", "confidence": "medium"}
    ]
    assert topics["cleanup"]["wi_ids"] == []
    captured = capsys.readouterr()
    assert captured.out.splitlines() == [
        "data end: 2026-12-29T00:00:06Z",
        "work items: 3, 2 with a review, 1 with a build",
        "topics: 3 with 3 changes, 1 link no work item",
        "builds: 1",
    ]
    assert "reviews link but that are not in the output: 99" in captured.err
    assert "definition 12 'review' is not in the definition map (1 runs)" in captured.err
    assert desk.store.read_bytes() == before


def states(desk, wi_id, *values):
    """Land the item's states, one a day from 1 December."""
    revisions = [first("Task", f"Synthetic task {wi_id}")]
    old = "Proposed"
    for rev, new in enumerate(values, start=2):
        revisions.append(upd(rev, rev, System__State=ch(old, new)))
        old = new
    with LandingStore.open(desk.store, clock=desk.clock) as store:
        ado.land(store, FakeAdo({wi_id: revisions}, {}), ids=[wi_id])


def in_progress(desk):
    results = compute(model.load(desk.data()))
    rows = trend.compute_trend(results, min_cell=1, with_open=True).rows
    return rows[-1]["in_progress"]


def test_removed_items_are_left_out_and_counted(desk, capsys):
    states(desk, 13, "Active", "Closed")  # a closed item, so that the trend has a row
    assert desk.run() == 0
    before = desk.data()
    assert in_progress(desk) == 2 and "Removed" not in capsys.readouterr().out
    states(desk, 11, "Active", "Removed")
    assert desk.run("--overwrite") == 0
    after = desk.data()
    assert [i["id"] for i in after["work_items"]] == [12, 13]
    assert after["topics"] == before["topics"] and in_progress(desk) == 1
    captured = capsys.readouterr()
    assert "Removed work items, left out: 1\n" in captured.out
    assert "not in the output: 99" in captured.err and "work item 11" not in captured.err


def test_an_item_taken_back_from_removed_is_parked_in_between(desk):
    states(desk, 13, "Active", "Removed", "Active", "Closed")
    assert desk.run() == 0
    (result,) = [r for r in compute(model.load(desk.data())) if r.item.id == 13]
    assert [(s.kind, (s.end - s.start) // (24 * HOUR)) for s in result.spans] == [
        ("coding", 1),
        ("parked", 1),
        ("coding", 1),
    ]
    assert "reopened" not in result.flags


@pytest.mark.parametrize("later", ["On hold", "Active"])
def test_a_removal_never_reads_as_finished_work(desk, later):
    # The state after it is unknown, or usable: the item is open either way.
    states(desk, 13, "Active", "Removed", later)
    assert desk.run() == 0
    (item,) = [i for i in desk.data()["work_items"] if i["id"] == 13]
    assert "Closed" not in {s["state"] for s in item["states"]}
    (result,) = [r for r in compute(model.load(desk.data())) if r.item.id == 13]
    assert "open" in result.flags


def test_land_then_normalize_then_report(world, capsys):  # noqa: F811
    assert world.land("--options", str(world.options_file())) == 0
    out, salt = world.dir / "input.json", world.dir / "salt"
    argv = ["normalize", "--store", str(world.store), "-o", str(out), "--salt-file", str(salt)]
    argv += ["--create-salt", "--definition", "10=review", "--definition", "nightly=nightly"]
    argv += ["--log-rules", str(world.dir / "rules.json")]
    argv += ["--spec-items", str(world.dir / "spec_items.tsv")]
    argv += ["--origin-date-field", "Custom.OriginDate"]
    assert cli.main(argv) == 0
    data = json.loads(out.read_text())
    assert {s["id"]: s.get("uid") for s in data["spec_items"]}[501] == UID_SRS
    assert data["topics"][0]["wi_ids"] == [101]
    capsys.readouterr()
    assert cli.main(["spans", str(out)]) == 0
    assert "11," in capsys.readouterr().out


def test_log_rules_refine_the_build_times(world):  # noqa: F811
    world.runs = [run_json(1, 10, "review", "1.2.999.1", topic="wi-101")]
    assert world.land("--options", str(world.options_file())) == 0
    out, salt = world.dir / "input.json", world.dir / "salt"
    salt.write_text("synthetic-salt-0123456789")

    def build(*extra):
        argv = ["normalize", "--store", str(world.store), "-o", str(out), "--overwrite"]
        argv += ["--salt-file", str(salt), "--definition", "10=review", *extra]
        assert cli.main(argv) == 0
        return json.loads(out.read_text())["topics"][0]["builds"][0]

    assert build()["ts_source"] == "ado_pipeline"
    refined = build("--log-rules", str(world.dir / "rules.json"))
    assert refined["ts_source"] == "log"
    assert refined["started_at"].startswith("2026-12-01T09:03:00")  # Europe/Berlin


def test_label_rules_reach_the_output(desk):
    rules = {"mandatory": ["Verified"], "extra": [{"repo": "r", "branch": "*", "labels": ["Lint"]}]}
    path = desk.dir / "labels.json"
    path.write_text(json.dumps(rules))
    assert desk.run(label_rules=path) == 0
    assert desk.data()["labels"] == rules
    assert model.read(desk.out).labels.mandatory == ("Verified",)


@pytest.mark.parametrize(
    ("rules", "message"),
    [
        ("{}", "no mandatory or extra"),
        ('{"mandatroy": ["Verified"]}', "no mandatory or extra"),
        ("[]", "not a JSON object"),
        ("{", "not JSON"),
        ('{"mandatory": [1]}', "labels.mandatory"),
    ],
)
def test_bad_label_rules_write_nothing(desk, capsys, rules, message):
    path = desk.dir / "labels.json"
    path.write_text(rules)
    assert desk.run(label_rules=path) == 2
    assert message in capsys.readouterr().err
    assert not desk.out.exists()


# ------------------------------------------------------------------- reproducibility


def test_same_store_and_salt_give_the_same_bytes(desk):
    assert desk.run() == 0
    first_run = desk.out.read_bytes()
    assert desk.run("--overwrite") == 0
    assert desk.out.read_bytes() == first_run


def test_as_of_leaves_out_what_was_landed_later(desk):
    assert desk.run() == 0
    first_run = desk.data()
    desk.clock.now += timedelta(hours=1)
    with LandingStore.open(desk.store, clock=desk.clock) as store:
        land(store, [change(204, "later", day=5)])
    assert desk.run("--overwrite") == 0
    assert "later" in {t["name"] for t in desk.data()["topics"]}
    assert desk.run("--overwrite", as_of=first_run["as_of"]) == 0
    assert desk.data() == first_run


def test_as_of_before_the_first_landing_is_refused(desk, capsys):
    assert desk.run(as_of="2026-12-05T00:00:00Z") == 2
    assert "before the first landing" in capsys.readouterr().err
    assert not desk.out.exists()


def test_a_source_that_did_not_land_lately_is_named(desk, capsys):
    desk.clock.now += timedelta(days=3)
    with LandingStore.open(desk.store, clock=desk.clock) as store:
        land(store, [change(204, "later", day=5)])
    assert desk.run() == 0
    err = capsys.readouterr().err
    assert "warning: work items last landed at" in err
    assert "warning: pipeline runs last landed at" in err
    assert "Gerrit changes last landed" not in err


def test_missing_sources_and_an_empty_store(tmp_path, capsys):
    desk = Desk(tmp_path)
    desk.store = tmp_path / "other.sqlite"
    with LandingStore.create(desk.store, clock=Clock()):
        pass
    assert desk.run() == 2
    assert "holds nothing yet" in capsys.readouterr().err
    with LandingStore.open(desk.store, clock=Clock()) as store:
        land(store, CHANGES)
    assert desk.run() == 0
    err = capsys.readouterr().err
    assert "no work items were landed" in err and "no pipeline runs were landed" in err


# -------------------------------------------------------------------------- people


def test_no_person_or_salt_reaches_the_output_or_the_terminal(desk, capsys):
    assert desk.run() == 0
    captured = capsys.readouterr()
    text = desk.out.read_text() + captured.out + captured.err
    for secret in (*SECRETS, "synthetic-salt"):
        assert secret not in text


def test_create_salt_makes_it_once_and_the_last_newline_is_no_part_of_it(desk, capsys):
    desk.salt = desk.dir / "new-salt"
    assert desk.run() == 2
    assert "--create-salt" in capsys.readouterr().err
    assert not desk.salt.exists()
    assert desk.run("--create-salt") == 0
    salt = desk.salt.read_bytes()
    assert len(salt.strip()) == 64
    if sys.platform != "win32":
        assert stat.S_IMODE(desk.salt.stat().st_mode) == 0o600
    first_run = desk.out.read_bytes()
    assert desk.run("--create-salt", "--overwrite") == 2
    assert desk.salt.read_bytes() == salt
    desk.salt.write_bytes(salt.strip())
    assert desk.run("--overwrite") == 0
    assert desk.out.read_bytes() == first_run


def test_a_refused_run_creates_no_salt(desk):
    desk.salt = desk.dir / "new-salt"
    assert desk.run("--create-salt", definition="12=nightly") == 2
    assert not desk.salt.exists()


# ------------------------------------------------------------------------ settings


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"definition": None}, "of kind review"),
        ({"definition": "10=gate"}, "is not one of"),
        ({"as_of": "2026-12-30"}, "needs a zone"),
        ({"team_field": "System.AssignedTo"}, "System.AssignedTo"),
        ({"join_window_minutes": -1}, "must not be negative"),
        ({"store": "missing.sqlite"}, "does not exist"),
        ({"output": "missing/input.json"}, "not a directory"),
        ({"work_item_type": "Requirement"}, "both a work item type and a spec type"),
    ],
)
def test_a_bad_setting_writes_nothing(desk, capsys, changes, message):
    assert desk.run(**changes) == 2
    assert message in capsys.readouterr().err
    assert not desk.out.exists()


def test_a_weak_salt_is_refused(desk, capsys):
    desk.salt.write_text("short\n")
    assert desk.run() == 2
    assert "at least 16 bytes" in capsys.readouterr().err


def test_an_existing_output_needs_overwrite_and_inputs_are_never_replaced(desk, capsys):
    desk.out.write_text("keep")
    assert desk.run() == 2
    assert desk.out.read_text() == "keep"
    for path, name in ((desk.store, "--store"), (desk.salt, "--salt-file")):
        before = path.read_bytes()
        assert desk.run("--overwrite", output=path) == 2
        assert desk.run("--overwrite", "--write-options", str(path)) == 2
        assert name in capsys.readouterr().err
        assert path.read_bytes() == before


def test_a_field_that_was_not_landed_is_named(desk, capsys):
    assert desk.run(team_field="Custom.Team", spec_repo="platform/specs") == 0
    err = capsys.readouterr().err
    assert "--team-field Custom.Team was not fetched" in err
    assert "--rank-field" not in err
    assert "--spec-repo platform/specs: no landed change" in err


def test_options_file_and_flags_give_the_same_output(desk, capsys):
    conf = desk.dir / "normalize.conf"
    extra = ["--ci-account", "5", "--topic-key", "topic", "--spec-repo", "platform/specs"]
    assert desk.run(*extra) == 0
    first_run = desk.out.read_bytes()
    assert desk.run(*extra, "--write-options", str(conf)) == 0
    assert desk.out.read_bytes() == first_run
    assert cli.main(["normalize", "--options", str(conf), "--overwrite"]) == 0
    assert desk.out.read_bytes() == first_run
    assert "create-salt = false" in conf.read_text()


# ----------------------------------------------------------- after the first review


def landed(desk, changes=(), runs=()):
    with LandingStore.open(desk.store, clock=desk.clock) as store:
        land(store, changes, runs)


@pytest.mark.parametrize(
    "changes", [{"work_item_type": "Requirement"}, {"label_rules": "bad"}, {"output": "dir"}]
)
def test_a_late_refusal_leaves_no_salt(desk, changes):
    (desk.dir / "bad").write_text('{"mandatory": [1]}')
    (desk.dir / "dir").mkdir()
    changes = {k: desk.dir / v if k != "work_item_type" else v for k, v in changes.items()}
    desk.salt = desk.dir / "new-salt"
    assert desk.run("--create-salt", "--overwrite", **changes) == 2
    assert not desk.salt.exists()


def test_a_failed_write_takes_the_new_salt_back(desk, monkeypatch):
    def full(*args):
        raise OSError("No space left on device")

    monkeypatch.setattr(normalizing, "_write", full)
    desk.salt = desk.dir / "new-salt"
    assert desk.run("--create-salt") == 2
    assert not desk.salt.exists()


@pytest.mark.parametrize(
    "footer",
    [
        "TFS: #11 Alice Example <alice@example.com>",
        "TFS: #11\nThanks to Alice Example <alice@example.com> for the report",
        "--- Alice Example wrote:\n\nTFS: #11",
    ],
)
def test_quoted_gerrit_text_stays_off_the_terminal(desk, capsys, footer):
    removal = "Removed Code-Review+2 by Bob O'Reviewer <bob@example.com>"
    message = msg("x", "2026-12-06 10:00:00.000000000", removal, REVIEWER, 1, "autogenerated:x")
    landed(desk, [change(205, "named", day=6, footers=(footer,), messages=[message])])
    assert desk.run() == 0
    err = capsys.readouterr().err
    assert "warning: change 205: vote removal without an account ID skipped: (text left out)" in err
    assert "warning: change 205 patchset 1: TFS footer, line " in err
    for name in ("Alice", "alice@", "Bob", "bob@"):
        assert name not in err


def test_a_store_that_lacks_build_logs_is_named(world, capsys):  # noqa: F811
    assert world.land("--options", str(world.options_file()), "--only", "pipelines") == 0
    argv = ["normalize", "--store", str(world.store), "-o", str(world.dir / "input.json")]
    argv += ["--salt-file", str(world.dir / "salt"), "--definition", "10=review"]
    rules = ["--log-rules", str(world.dir / "rules.json")]
    assert cli.main([*argv, "--create-salt"]) == 0
    assert "build logs" not in capsys.readouterr().err
    assert cli.main([*argv, *rules, "--overwrite"]) == 0
    assert "no build logs were landed" in capsys.readouterr().err


def test_build_logs_behind_the_other_sources_are_named(world, capsys):  # noqa: F811
    assert world.land("--options", str(world.options_file())) == 0
    with LandingStore.open(world.store, clock=Clock(START)) as store:
        land(store, CHANGES, RUNS)
    argv = ["normalize", "--store", str(world.store), "-o", str(world.dir / "input.json")]
    argv += ["--salt-file", str(world.dir / "salt"), "--create-salt", "--definition", "10=review"]
    assert cli.main([*argv, "--log-rules", str(world.dir / "rules.json")]) == 0
    assert "warning: build logs last landed at" in capsys.readouterr().err


@pytest.mark.parametrize("name", ["log-rules", "label-rules", "spec-items", "options"])
def test_no_input_file_is_replaced(desk, capsys, name):
    path = desk.dir / "some-input"
    path.write_text("")
    assert desk.run("--overwrite", output=path, **{name: path}) == 2
    assert f"would replace the --{name} file" in capsys.readouterr().err
    assert path.read_text() == ""


OPTION_CHANGES = [
    change(301, "gap", day=1),
    change(302, "gap", day=5),
    change(
        303,
        "late",
        day=7,
        messages=[
            ci_comment("late", "2026-12-07 11:30:00.000000000", "Verified+1"),
            msg("human", "2026-12-07 12:01:00.000000000", "build done", REVIEWER, 1),
        ],
    ),
]
OPTION_RUNS = [
    build_run(7003, "late", day=7, queued="10:30:00", finished="11:00:00"),
    build_run(7005, "late", day=7, queued="11:40:00", finished="12:00:00"),
    {
        **build_run(7004, None, day=7, queued="10:30:00", finished="11:00:00"),
        "templateParameters": {"review_topic": "late"},
    },
]


@pytest.mark.parametrize(
    ("option", "value", "difference"),
    [
        ("reuse-gap-days", 2, lambda d: len([t for t in d["topics"] if t["name"] == "gap"])),
        ("join-window-minutes", 45, lambda d: "7003" in covered(d)),
        ("ci-account", REVIEWER, lambda d: "7005" in covered(d)),
        ("topic-key", "review_topic", lambda d: [b["id"] for b in topic(d, "late")["builds"]]),
        ("spec-repo", "platform/kernel", lambda d: topic(d, "late").get("role")),
        ("spec-type", "Task Group", lambda d: [s["id"] for s in d.get("spec_items", [])]),
        ("goal-type", "Goal", lambda d: [s["id"] for s in d.get("spec_items", [])]),
        ("team-field", "Custom.Team", lambda d: d["work_items"][0]["team"]),
        ("rank-field", "Custom.Team", lambda d: ranks(d)),
        ("origin-date-field", "Custom.Origin", lambda d: d["spec_items"][0].get("origin_at")),
        ("origin-kind-field", "Custom.Kind", lambda d: d["spec_items"][0].get("origin_kind")),
    ],
)
def test_each_option_changes_the_output(desk, option, value, difference):
    extra = {"Custom__Team": ch(None, "7"), "Custom__Origin": ch(None, "2026-11-01T00:00:00Z")}
    updates = {
        11: [first("Task", "Synthetic", **extra)],
        21: [first("Feature", "Synthetic", Custom__Kind=ch(None, "bid"), **extra)],
        22: [first("Task Group", "Synthetic")],
        23: [first("Goal", "Synthetic")],
    }
    fields = ado.AdoFields(extra=("Custom.Team", "Custom.Origin", "Custom.Kind"))
    with LandingStore.open(desk.store, clock=desk.clock) as store:
        ado.land(store, FakeAdo(updates, {}), ids=list(updates), fields=fields)
    landed(desk, OPTION_CHANGES, OPTION_RUNS)
    assert desk.run() == 0
    default = difference(desk.data())
    assert desk.run("--overwrite", f"--{option}", str(value)) == 0
    assert difference(desk.data()) != default


def topic(data, name):
    return next(t for t in data["topics"] if t.get("name") == name)


def covered(data):
    return {str(b["id"]) for b in topic(data, "late")["builds"] if b.get("tested_links")}


def ranks(data):
    return [c for c in data["work_items"][0]["history"]["changes"] if c["field"] == "rank"]


@pytest.mark.parametrize("days", [10**12, -1])
def test_an_absurd_gap_is_a_setting_error(desk, days):
    assert desk.run(reuse_gap_days=days) == 2
