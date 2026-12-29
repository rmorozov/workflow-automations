"""`cycle-time item ID`: refresh one work item, draw it, list its missing links (CT-028)."""

import json
import re
import urllib.parse
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest
from test_ado_ingest import UID_SRS, FakeAdo, ch, first, rel, upd
from test_gerrit import reply
from test_landing import RULES
from test_normalize import AUTHOR, SECRETS, build_run, change, ci_comment, gt, msg
from test_pipelines import FakeBuildClient

from workflow_automations.cycle_time import cli, item, landing
from workflow_automations.cycle_time.execution_view import ExecutionView, ItemLink
from workflow_automations.cycle_time.ingest import ado, gerrit, pipelines
from workflow_automations.cycle_time.ingest.pipelines import DefinitionMap
from workflow_automations.cycle_time.store import LandingStore

NOW = datetime(2026, 12, 20, tzinfo=UTC)


class Gerrit:
    """Answers the searches that `item` sends; full-text terms match whole words."""

    def __init__(self, changes):
        self.changes = changes
        self.queries = []

    def _match(self, data, field, value):
        words = re.compile(rf"(?<!\w){re.escape(value)}(?!\w)")
        if field == "message":
            newest = max(data["revisions"].values(), key=lambda r: r["_number"])
            return words.search(newest["commit"]["message"])
        if field == "comment":
            return any(words.search(m["message"]) for m in data["messages"])
        if field == "change":
            return str(data["_number"]) == value
        topic = data.get("topic", "")
        return topic == value if field == "topic" else words.search(topic)

    def __call__(self, path):
        if path == gerrit.VERSION_PATH:
            return reply("3.9.1")
        (query,) = urllib.parse.parse_qs(urllib.parse.urlsplit(path).query)["q"]
        self.queries.append(query)
        search = query[1 : query.index(")")]
        terms = [t.split(":", 1) for t in search.split(" OR ")]
        return reply(
            [d for d in self.changes if any(self._match(d, f, v.strip('"')) for f, v in terms)]
        )


class Builds(FakeBuildClient):
    def get_builds(self, project, *, build_ids=None, **kwargs):
        if build_ids is not None:
            self.calls.append((project, {"build_ids": build_ids}))
            return [NS(serialize=lambda r=r, **_: r) for r in self.runs if r["id"] in build_ids]
        return super().get_builds(project, **kwargs)


def named(build_id, ps=1, day=2, at="11:05:00"):
    text = f"Patch Set {ps}: Verified+1\n\nbuild-run-id: {build_id}"
    return ci_comment(f"c{build_id}", gt(day, at), text, ps)


def task(kind="Task", links=(501,), title="Synthetic task"):
    relations = NS(added=[rel(i) for i in links], removed=None) if links else None
    return [
        first(kind, title, relations=relations),
        upd(2, 2, System__State=ch("Proposed", "Active")),
    ]


class Desk:
    """Fake servers and the two options files; ``land`` and ``item`` run against them."""

    def __init__(self, path, monkeypatch):
        self.dir = path
        self.store = path / "landing.sqlite"
        self.out = path / "trace.json"
        self.now = NOW
        self.broken = set()
        self.ado = FakeAdo(
            {
                11: task(),
                12: task(links=()),
                13: task("Bug", links=()),
                14: task(title="[Decomposition] split SRS 501"),
                15: [first("Task", "Synthetic, never started")],
                501: [first("Requirement", "Synthetic SRS")],
            },
            {},
        )
        self.gerrit = Gerrit(
            [
                change(201, "login", day=2, footers=("TFS: #11",), messages=[named(7001)]),
                change(202, "login", day=2),
                change(203, "wi-12", day=3),
                change(204, "other", day=3, footers=("Not a footer: 11",)),
            ]
        )
        # 202 was open when the build was queued, so CI comments on it as well.
        self.gerrit.changes[1]["messages"].append(named(7001))
        self.builds = Builds(
            [
                build_run(7001, "login", day=2, queued="10:30:00", finished="11:00:00"),
                build_run(7002, "other", day=3, queued="10:30:00", finished="11:00:00"),
            ]
        )
        self.share = path / "share"
        (self.share / "26.0.7001").mkdir(parents=True)
        (self.share / "26.0.7001" / "build.log").write_text(
            "[2026-12-02 11:31:00] start\n[2026-12-02 11:59:00] end\n"
        )
        (path / "rules.json").write_text(json.dumps(RULES))
        (path / "labels.json").write_text(json.dumps({"mandatory": ["Verified"]}))
        (path / "ids.txt").write_text("12\n13\n")
        self.land_conf = self.write(
            "land.conf",
            store=self.store,
            ado_url="https://ado.example.test/coll",
            ado_ids=path / "ids.txt",
            gerrit_url="https://gerrit.example.test",
            gerrit_auth="none",
            pipelines_project="Platform",
            definition="[10=review]",
            share_root=self.share,
            log_rules=path / "rules.json",
        )
        self.normalize_conf = self.write(
            "normalize.conf",
            store=self.store,
            definition="[10=review]",
            log_rules=path / "rules.json",
            label_rules=path / "labels.json",
        )
        monkeypatch.setattr(landing, "ado_clients", self.ado_clients)
        monkeypatch.setattr(landing, "gerrit_transport", self.gerrit_transport)

    def write(self, name, **values):
        path = self.dir / name
        path.write_text("".join(f"{k.replace('_', '-')} = {v}\n" for k, v in values.items()))
        return path

    def _check(self, name):
        if name in self.broken:
            raise ConnectionError(f"{name} is down")

    @contextmanager
    def ado_clients(self, url, cert_dir):
        self._check("ado")
        yield NS(
            get_work_item_tracking_client=lambda: self.ado, get_build_client=lambda: self.builds
        )

    @contextmanager
    def gerrit_transport(self, settings, cert_dir):
        self._check("gerrit")
        yield self.gerrit

    def clock(self):
        self.now += timedelta(seconds=1)
        return self.now

    def item(self, wi_id, *extra, land=True):
        argv = ["item", str(wi_id), "--normalize-options", str(self.normalize_conf)]
        argv += ["--land-options", str(self.land_conf)] if land else []
        argv += ["-o", str(self.out), "--overwrite", *extra]
        return item.main(argv, clock=self.clock)

    def land(self):
        """A full landing: work items 12 and 13, change 203 and every run."""
        with LandingStore.create(self.store, clock=self.clock) as store:
            ado.land(store, self.ado, ids=[12, 13])
            with store.run(gerrit.SOURCE, meta={"gerrit_version": "3.9.1"}) as run:
                run.put_json(gerrit.KIND_CHANGE, 203, self.gerrit.changes[2])
            pipelines.land_runs(
                store, self.builds, "Platform", min_time=datetime(2026, 11, 1, tzinfo=UTC)
            )

    def normalize(self):
        out = self.dir / "input.json"
        (self.dir / "salt").write_text("synthetic-salt-0123456789")
        argv = ["normalize", "--options", str(self.normalize_conf), "-o", str(out), "--overwrite"]
        assert cli.main([*argv, "--salt-file", str(self.dir / "salt")]) == 0
        return out.read_text()

    def lanes(self):
        events = json.loads(self.out.read_text())["traceEvents"]
        return [e["args"]["name"] for e in events if e["name"] == "thread_name"]


@pytest.fixture
def desk(tmp_path, monkeypatch):
    return Desk(tmp_path, monkeypatch)


def gaps(out):
    return [line[2:] for line in out.splitlines() if line.startswith("- ")]


# ------------------------------------------------------------------------- refresh


def test_one_command_fetches_draws_and_finds_every_link(desk, capsys):
    assert desk.item(11) == 0
    out, err = capsys.readouterr()
    assert out.splitlines() == [
        "work-items: landed work item 11 and 1 linked",
        "gerrit: landed 2 changes in 1 topics link the work item",
        "pipelines: landed 1 new or unfinished review runs",
        "logs: landed 1 runs walked, 1 log excerpts",
        "work item 11: Task, Active, data end 2026-12-20T00:00:19Z",
        "cycle: 423.0 h, 2026-12-02T09:02:00Z to 2026-12-20T00:00:19Z"
        " (activity_before_active, open)",
        "spans: close_lag 415.0 h, review_wait 6.5 h, submit_wait 1.0 h, ci_run 0.5 h,"
        " ci_queue 0.0 h",
        "linked: 1 topics, 2 changes, 1 builds",
        "missing links: none",
        f"timeline: {desk.out} (open it in https://ui.perfetto.dev)",
    ]
    assert desk.lanes() == [
        "WI 11 Task",
        "WI 11 · ADO",
        "WI 11 · Gerrit",
        "WI 11 · CI login",
        "WI 11 · CI login · Verified",
    ]
    assert "warning" not in err


def test_only_the_items_data_is_asked_for(desk):
    assert desk.item(11) == 0
    assert set(desk.ado.calls) == {11, 501}
    first_query, second = desk.gerrit.queries
    assert first_query.startswith('(message:"11" OR topic:"wi-11" OR intopic:"wi-11" OR ')
    assert 'after:"2026-12-01 09:01:00.000 +0000"' in first_query  # the item's creation
    assert second.startswith('(topic:"login" OR ')
    with LandingStore.open(desk.store, item=11) as store:
        runs, _ = pipelines.read_runs(store, DefinitionMap.from_mapping({"10": "review"}))
    assert [r.id for r in runs] == [7001]


def test_a_renamed_topic_leads_to_the_changes_under_its_other_name(desk, capsys):
    renamed = change(
        205,
        "login-v2",
        day=2,
        footers=("TFS: #12",),
        messages=[
            msg("t", gt(2, "12:00:00"), "Topic changed from old-login to login-v2", AUTHOR, 1)
        ],
    )
    desk.gerrit.changes += [renamed, change(206, "old-login", day=2)]
    assert desk.item(12) == 0
    assert "3 changes in 2 topics" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("topic", "text"),
    [
        ("crash", "Topic changed from wi-13 to crash"),
        ("crash", "Topic changed from wi-13-crash to crash"),
        (None, "Topic wi-13 removed"),
    ],
)
def test_a_change_that_gave_up_the_items_topic_is_found(desk, capsys, topic, text):
    message = msg("t", gt(4, "12:00:00"), text, AUTHOR, 1)
    desk.gerrit.changes.append(change(220, topic, day=4, messages=[message]))
    assert desk.item(13) == 0
    out = capsys.readouterr().out
    assert "landed 1 changes in 1 topics" in out
    assert "no review:" not in out


@pytest.mark.parametrize(
    ("topic", "text"),
    [("split", "Topic changed from login to split"), (None, "Topic login removed")],
)
def test_a_sibling_that_left_the_topic_is_found(desk, capsys, topic, text):
    left = msg("t", gt(2, "12:00:00"), text, AUTHOR, 1)
    desk.gerrit.changes.append(change(221, topic, day=2, messages=[left]))
    assert desk.item(11) == 0
    assert "landed 3 changes in 1 topics" in capsys.readouterr().out


def test_a_change_that_only_the_store_links_is_refreshed(desk):
    """Its footer went into the store by an earlier landing; no search term finds it now."""
    old = change(222, "gone", day=4, footers=("TFS: #13",))
    desk.land()
    with LandingStore.open(desk.store, clock=desk.clock) as store:
        with store.run(gerrit.SOURCE, meta={"gerrit_version": "3.9.1"}) as run:
            run.put_json(gerrit.KIND_CHANGE, 222, old)
    desk.gerrit.changes.append(change(222, "gone", day=4))
    assert desk.item(13) == 0
    assert "change:222" in desk.gerrit.queries[0]
    with LandingStore.open(desk.store, item=13) as store:
        (*_, record) = store.history(gerrit.SOURCE, gerrit.KIND_CHANGE, 222)
    assert "TFS" not in record.text()


def test_only_review_runs_of_the_item_are_landed_and_walked(desk, capsys):
    for conf in (desk.land_conf, desk.normalize_conf):
        conf.write_text(conf.read_text().replace("10=review", "review=review, 12=nightly"))
    desk.builds.runs += [
        {
            **build_run(i, "login", day=2, queued="10:40:00", finished="11:00:00"),
            "definition": {"id": 12, "name": "Release"},
        }
        for i in (7008, 7009)
    ]
    assert desk.item(11) == 0
    assert "pipelines: landed 1 new" in capsys.readouterr().out
    desk.store.unlink()
    del desk.builds.runs[-1]["finishTime"]
    desk.land()
    desk.builds.calls.clear()
    # Another topic's run that can't be read is none of this item's business.
    desk.builds.runs.append({**desk.builds.runs[1], "id": 7050, "startTime": "no time"})
    assert desk.item(11) == 0
    assert all("build_ids" not in call for _, call in desk.builds.calls)
    assert "logs: landed 1 runs walked" in capsys.readouterr().out


def test_an_item_refresh_changes_nothing_for_normalize(desk):
    desk.land()
    before = desk.normalize()
    desk.now += timedelta(days=2)
    assert desk.item(11) == 0
    assert desk.item(12) == 0
    assert desk.normalize() == before


def test_a_later_full_landing_does_not_bring_the_refreshed_item_in(desk):
    desk.land()
    assert desk.item(11) == 0
    with LandingStore.open(desk.store, clock=desk.clock) as store:
        ado.land(store, desk.ado, ids=[12, 13])
        assert not store.history(ado.SOURCE, ado.KIND, 11)
        assert {r.params.get("item") for r in store.runs()} == {None}
    data = json.loads(desk.normalize())
    assert [w["id"] for w in data["work_items"]] == [12, 13]
    assert "spec_items" not in data


def test_a_refresh_by_another_process_is_hidden_after_a_snapshot(desk):
    desk.land()
    with LandingStore.open(desk.store) as store:
        with store.snapshot():
            before = store.runs()
        assert desk.item(11) == 0
        assert store.runs() == before


def test_items_do_not_read_each_others_refresh(desk, capsys):
    assert desk.item(11) == 0
    assert desk.item(12, land=False) == 2
    assert "holds nothing yet" in capsys.readouterr().err


def test_runs_are_fetched_only_since_the_last_full_landing(desk):
    desk.builds.runs.append(
        {**build_run(7003, "login", day=2, queued="12:00:00", finished="13:00:00"), "result": None}
    )
    del desk.builds.runs[-1]["finishTime"]
    desk.land()
    landed_at = desk.now
    desk.builds.calls.clear()
    desk.now += timedelta(days=1)
    desk.builds.runs[-1] = build_run(7003, "login", day=2, queued="12:00:00", finished="13:00:00")
    assert desk.item(11) == 0
    (_, unfinished), (_, window), *_ = desk.builds.calls
    assert unfinished == {"build_ids": [7003]}
    assert window["definitions"] == [10]
    assert landed_at - timedelta(hours=2) < window["min_time"] < landed_at
    with LandingStore.open(desk.store, item=11) as store:
        (record,) = store.latest(pipelines.SOURCE, pipelines.KIND)[2:]
    assert record.json()["result"] == "succeeded"


def test_a_landing_of_other_pipelines_or_another_window_does_not_count(desk):
    desk.now = datetime(2026, 12, 10, tzinfo=UTC)
    start = datetime(2026, 12, 2, tzinfo=UTC)
    with LandingStore.create(desk.store, clock=desk.clock) as store:
        for extra in ({"definitions": [12]}, {"min_time": datetime(2026, 12, 5, tzinfo=UTC)}):
            values = {"min_time": datetime(2026, 11, 1, tzinfo=UTC), **extra}
            pipelines.land_runs(store, Builds([]), "Platform", **values)
        pipelines.land_runs(store, Builds([]), "Other", min_time=datetime(2026, 11, 1, tzinfo=UTC))
        assert pipelines._landed_until(store, "Platform", [10], start) == start
        pipelines.land_runs(
            store, Builds([]), "Platform", min_time=start, max_time=start + timedelta(days=2)
        )
        until = pipelines._landed_until(store, "Platform", [10], start)
        assert until == start + timedelta(days=2) - timedelta(hours=1)


# ----------------------------------------------------------------------- failures


def test_a_source_that_is_down_leaves_a_timeline_and_exit_code_1(desk, capsys):
    assert desk.item(11) == 0
    before = desk.lanes()
    desk.broken = {"gerrit"}
    capsys.readouterr()
    assert desk.item(11) == 1
    out = capsys.readouterr().out
    assert "gerrit: FAILED, ConnectionError: gerrit is down" in out
    assert desk.lanes() == before


def test_a_removed_item_is_not_drawn(desk, capsys):
    desk.ado.updates[11].append(upd(3, 3, System__State=ch("Active", "Removed")))
    assert desk.item(11) == 0
    out = capsys.readouterr().out
    assert "work item 11: Removed" in out and "not measured" in out and "open" not in out
    assert not desk.out.exists()


def test_ado_down_uses_the_landed_work_item(desk, capsys):
    desk.land()
    desk.broken = {"ado"}
    assert desk.item(12) == 1
    out = capsys.readouterr().out
    assert "work-items: FAILED" in out and "pipelines: FAILED" in out
    assert "WI 12 · Gerrit" in desk.lanes()


def test_an_unreadable_neighbour_or_an_empty_share_does_not_cost_the_item(desk, capsys):
    desk.ado.updates[501] = [first("Requirement", "Ask Bob <bob@example.test>")]
    desk.share.rename(desk.dir / "elsewhere")
    desk.share.mkdir()
    assert desk.item(11) == 1
    out, err = capsys.readouterr()
    assert "work-items: landed work item 11 and 0 linked" in out
    assert "linked work items not read" in err and "bob@" not in err
    assert "is empty; is the share mounted?" in out
    assert desk.out.exists()


def test_an_unknown_work_item_writes_nothing(desk, capsys):
    assert desk.item(99) == 2
    out, err = capsys.readouterr()
    assert "work-items: FAILED, LookupError: work item 99 is missing or unreadable" in out
    assert "work item 99 is not in" in err
    assert not desk.out.exists()


def test_a_requirement_has_no_timeline(desk, capsys):
    assert desk.item(501) == 2
    assert "501 is a Requirement" in capsys.readouterr().err


def test_an_item_that_never_started_has_no_trace_file(desk, capsys):
    assert desk.item(15) == 0
    assert "timeline: not written" in capsys.readouterr().out
    assert not desk.out.exists()


def test_without_land_options_the_store_is_only_read(desk, capsys):
    assert desk.item(11) == 0
    before, trace = desk.store.read_bytes(), desk.out.read_text()
    desk.broken = {"ado", "gerrit"}
    capsys.readouterr()
    assert desk.item(11, land=False) == 0
    assert "landed" not in capsys.readouterr().out
    assert desk.out.read_text() == trace
    assert desk.store.read_bytes() == before


# ------------------------------------------------------------------- missing links


def test_missing_requirement_footer_and_build(desk, capsys):
    assert desk.item(12) == 0
    assert gaps(capsys.readouterr().out) == [
        "no link to a requirement",
        "change 203: linked by the topic name only; add a 'TFS: #12' footer",
        "topic wi-12: no review build is linked to it",
        "change 203: merged without a vote on Verified",
    ]


def test_a_bug_needs_no_requirement_and_a_decomposition_task_no_review(desk, capsys):
    assert desk.item(13) == 0
    (gap,) = gaps(capsys.readouterr().out)
    assert gap.startswith("no review: no commit message has a 'TFS: #13' footer")
    assert desk.item(14) == 0
    assert gaps(capsys.readouterr().out) == []


def test_a_link_to_something_else_is_named(desk, capsys):
    desk.ado.updates[12] = task(links=(13,))
    assert desk.item(12) == 0
    assert "no link to a requirement; it links to 13, not known as requirements" in (
        capsys.readouterr().out
    )


def test_a_requirement_from_the_spec_items_file_is_known(desk, capsys):
    (desk.dir / "spec.tsv").write_text(f"uid\tado_id\n{UID_SRS}\t501\n")
    desk.normalize_conf.write_text(
        desk.normalize_conf.read_text() + f"spec-items = {desk.dir / 'spec.tsv'}\n"
    )
    del desk.ado.updates[501]
    assert desk.item(11) == 0
    assert gaps(capsys.readouterr().out) == []


def test_the_view_gives_the_title_and_the_srs_link(desk, capsys, monkeypatch):
    link = {"type": "", "planning_parent": "", "criteria": {}}
    views = {
        i: ItemLink(uid=f"u{i}", ado_id=i, srs=(UID_SRS,), tier="open", **link) for i in (12, 13)
    }
    folder = desk.dir / "view"
    folder.mkdir()
    monkeypatch.setattr(item.execution_view, "read", lambda _: ExecutionView("c", views, {}, 0))
    assert desk.item(12, "--view", str(folder)) == 0
    assert "no link to a requirement" not in capsys.readouterr().out
    assert "WI 12: Synthetic task" in desk.out.read_text()
    assert desk.item(13, "--view", str(folder)) == 0
    assert "nightlies are not read here" in capsys.readouterr().out
    assert desk.item(13, "--view", str(folder), "-o", str(folder / "x.json")) == 2
    assert "inside the --view" in capsys.readouterr().err


def test_a_bad_view_is_refused_before_a_request(desk):
    assert desk.item(11, "--view", str(desk.dir / "nope")) == 2
    assert not desk.store.exists() and not desk.ado.calls


def test_a_change_without_a_topic_cannot_have_builds(desk, capsys):
    desk.gerrit.changes.append(change(207, None, day=4, footers=("TFS: #13",)))
    assert desk.item(13) == 0
    assert "change 207: has no topic, so no build can be linked to it" in (
        gaps(capsys.readouterr().out)
    )


@pytest.mark.parametrize(
    ("text", "gap"),
    [
        (None, "no CI comment names it, so what it tested is unknown"),
        ("Patch Set 1: Verified+1", "linked to change 208 by time only"),
        ("Done\n\nbuild-run-id: 7010", "cast no vote, so its labels are unknown"),
    ],
)
def test_a_build_that_ci_comments_do_not_name(desk, capsys, text, gap):
    messages = [ci_comment("c", gt(4, "11:05:00"), text)] if text else []
    desk.gerrit.changes.append(
        change(208, "crash", day=4, footers=("TFS: #13",), messages=messages)
    )
    desk.builds.runs.append(build_run(7010, "crash", day=4, queued="10:30:00", finished="11:00:00"))
    assert desk.item(13) == 0
    out, err = capsys.readouterr()
    found = [g for g in gaps(out) if g.startswith("build 7010: ")]
    assert len(found) == 2 and gap in found[0]
    assert "not found in its logs" in found[1]  # it has no log directory
    assert "runs without a directory: 7010" in err
    assert "no CI comment names changes" not in err


def test_only_problems_of_this_item_are_reported(desk, capsys):
    dropped = change(209, "drop", day=4, footers=("TFS: #13", ""))
    desk.gerrit.changes += [dropped, change(210, "drop2", day=4, footers=("TFS: #12", ""))]
    desk.land()
    with LandingStore.open(desk.store, clock=desk.clock) as store:
        with store.run(gerrit.SOURCE, meta={"gerrit_version": "3.9.1"}) as run:
            for data in desk.gerrit.changes[-2:]:
                run.put_json(gerrit.KIND_CHANGE, data["_number"], data)
    capsys.readouterr()
    assert desk.item(13, land=False) == 0
    err = capsys.readouterr().err
    assert "change 209: TFS #13 was in an earlier patchset's footer only" in err
    assert "210" not in err


# ------------------------------------------------------------------------ settings


def test_no_person_reaches_the_trace_or_the_terminal(desk, capsys):
    assert desk.item(11) == 0
    captured = capsys.readouterr()
    for secret in (*SECRETS, "Synthetic task"):
        assert secret not in desk.out.read_text() + captured.out + captured.err


def test_the_trace_replaces_nothing_unasked(desk, capsys):
    desk.out.write_text("keep")
    argv = ["item", "11", "--normalize-options", str(desk.normalize_conf)]
    assert item.main([*argv, "-o", str(desk.out)], clock=desk.clock) == 2
    assert "--overwrite" in capsys.readouterr().err
    assert desk.out.read_text() == "keep"
    assert desk.item(11) == 0
    for name in ("landing.sqlite", "land.conf", "normalize.conf", "rules.json", "ids.txt"):
        before = (desk.dir / name).read_bytes()
        assert desk.item(11, "-o", str(desk.dir / name)) == 2
        assert "would replace" in capsys.readouterr().err
        assert (desk.dir / name).read_bytes() == before


def test_settings_that_do_not_fit_are_refused_before_a_request(desk, capsys):
    conf = desk.normalize_conf
    text = conf.read_text()
    for changed, message in (
        (text.replace("landing.sqlite", "other.sqlite"), "different stores"),
        (text + "as-of = 2026-12-05T00:00:00Z\n", "as-of"),
        (text.replace("10=review", "10=nightly"), "of kind review"),
    ):
        conf.write_text(changed)
        assert desk.item(11) == 2
        assert message in capsys.readouterr().err
    assert not desk.store.exists() and not desk.ado.calls


@pytest.mark.parametrize("value", ["0", "x", "-1", "1.5"])
def test_a_bad_id_is_refused(desk, value):
    with pytest.raises(SystemExit):
        desk.item(value)


def test_the_cli_hands_item_over(desk, capsys):
    with pytest.raises(SystemExit) as stop:
        cli.main(["item", "--help"])
    assert stop.value.code == 0
    assert "--land-options" in capsys.readouterr().out
