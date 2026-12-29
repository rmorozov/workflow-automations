"""`cycle-time finished`: open Tasks whose linked changes are all over (CT-033)."""

import re
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest
from test_ado_ingest import FakeAdo, ch, first, upd
from test_gerrit import reply
from test_normalize import AUTHOR, SECRETS, change, gt, land, msg

from workflow_automations.cycle_time import cli, finished
from workflow_automations.cycle_time.ingest import ado, gerrit
from workflow_automations.cycle_time.store import LandingStore

LANDED = datetime(2026, 12, 20, tzinfo=UTC)
SPEC = "platform/specs"


def task(state="Active", day=2, kind="Task"):
    return [
        first(kind, "Synthetic secret title"),
        upd(2, day, System__State=ch("Proposed", state)),
    ]


def tfs(*ids):
    return ("TFS: " + ", ".join(f"#{i}" for i in ids),)


def abandoned(number, topic, *, day, **kwargs):
    data = change(number, topic, day=day, merged=False, **kwargs)
    data["status"] = "ABANDONED"
    data["messages"].append(
        msg(f"{number}a", gt(day, "12:00:00"), "Abandoned", AUTHOR, 1, gerrit.TAG_ABANDON)
    )
    return data


def revert(number, target, *, day, topic="undo", **kwargs):
    """A change whose message has git's revert line for ``target``."""
    data = change(number, topic, day=day, **kwargs)
    commit = data["revisions"][data["current_revision"]]["commit"]
    line = f"This reverts commit {target['current_revision']}.\n\n"
    commit["message"] = commit["message"].replace("Longer text.\n\n", line)
    return data


def draft(number, topic, *, day, **kwargs):
    data = change(number, topic, day=day, merged=False, **kwargs)
    data["work_in_progress"] = True
    data["messages"][0]["tag"] = gerrit.TAG_UPLOAD_WIP
    return data


def on(data, **fields):
    return {**data, **fields}


class Desk:
    def __init__(self, path):
        self.dir = path
        self.store = path / "landing.sqlite"
        self.conf = path / "normalize.conf"
        self.now = LANDED
        self.settings(spec_repo=f"[{SPEC}]")

    def settings(self, **values):
        lines = [f"store = {self.store}"]
        lines += [f"{k.replace('_', '-')} = {v}" for k, v in values.items()]
        self.conf.write_text("\n".join(lines) + "\n")

    def clock(self):
        return self.now

    def land(self, items, changes):
        opened = LandingStore.open if self.store.exists() else LandingStore.create
        with opened(self.store, clock=self.clock) as store:
            if items:
                ado.land(store, FakeAdo(items, {}), ids=list(items))
            if changes is not None:
                land(store, changes)

    def run(self, *extra):
        argv = ["finished", "--normalize-options", str(self.conf), *extra]
        return finished.main(argv, clock=self.clock)


@pytest.fixture
def desk(tmp_path):
    return Desk(tmp_path)


def rows(text):
    """Task ID → the row's other cells."""
    table = [line.strip("| ").split(" | ") for line in text.splitlines() if line.startswith("| ")]
    return {int(cells[0]): cells[1:] for cells in table if cells[0].isdecimal()}


def listed(desk, capsys, changes, items=None, *extra):
    desk.land(items or {11: task()}, changes)
    assert desk.run(*extra) == 0
    return rows(capsys.readouterr().out)


# ------------------------------------------------------------------ which are listed


def test_two_merged_topics_are_listed(desk, capsys):
    changes = [
        change(201, "login", day=3, footers=tfs(11)),
        on(change(202, "login-52", day=5, footers=tfs(11)), branch="rel-5.2"),
    ]
    assert listed(desk, capsys, changes) == {
        11: ["Active", "2", "0", "main, rel-5.2", "2026-12-05", "14"]
    }


@pytest.mark.parametrize("still_open", [change, draft])
def test_an_open_topic_keeps_the_task_out(desk, capsys, still_open):
    kwargs = {"merged": False} if still_open is change else {}
    changes = [
        change(201, "login", day=3, footers=tfs(11)),
        still_open(202, "login-ui", day=3, footers=tfs(11), **kwargs),
    ]
    assert listed(desk, capsys, changes) == {}


def test_an_open_change_without_the_footer_keeps_its_topic_open(desk, capsys):
    changes = [
        change(201, "login", day=3, footers=tfs(11)),
        change(202, "login", day=3, merged=False),
    ]
    assert listed(desk, capsys, changes) == {}


def test_a_restored_change_is_open_again(desk, capsys):
    data = abandoned(202, "login", day=3)
    data["status"] = "NEW"
    data["messages"].append(
        msg("202r", gt(3, "13:00:00"), "Restored", AUTHOR, 1, gerrit.TAG_RESTORE)
    )
    assert listed(desk, capsys, [change(201, "login", day=3, footers=tfs(11)), data]) == {}


def test_abandoned_changes_alone_list_nothing_but_do_not_block(desk, capsys):
    changes = [
        abandoned(201, "gone", day=3, footers=tfs(11)),
        abandoned(202, "second", day=3, footers=tfs(12)),
        change(203, "third", day=3, footers=tfs(12)),
    ]
    found = listed(desk, capsys, changes, {11: task(), 12: task()})
    assert set(found) == {12} and found[12][1] == "1"


def test_topic_name_alone_links(desk, capsys):
    assert set(listed(desk, capsys, [change(201, "wi-11-login", day=3)])) == {11}


def test_a_change_that_names_two_tasks_counts_for_both(desk, capsys):
    changes = [change(201, "login", day=3, footers=tfs(11, 12))]
    assert set(listed(desk, capsys, changes, {11: task(), 12: task()})) == {11, 12}


def test_only_open_tasks_are_listed(desk, capsys):
    items = {
        11: task("Closed"),
        12: task("Removed"),
        13: task("Resolved"),
        14: task(kind="Bug"),
        15: [first("Task", "Never started")],
        16: task(),
    }
    changes = [change(201, "login", day=3, footers=tfs(11, 12, 13, 14, 15))]
    found = listed(desk, capsys, changes, items)
    assert {i: cells[0] for i, cells in found.items()} == {13: "Resolved", 15: "Proposed"}


def test_an_unknown_state_is_reported_not_listed(desk, capsys):
    desk.land({11: task("On Hold")}, [change(201, "login", day=3, footers=tfs(11))])
    assert desk.run() == 0
    captured = capsys.readouterr()
    assert rows(captured.out) == {}
    assert "work item 11: state 'On Hold' is not a cycle-time state" in captured.err


# ------------------------------------------------------------------------ spec topics


def test_a_merged_spec_topic_alone_lists_nothing(desk, capsys):
    spec = on(change(201, "srs", day=3, footers=tfs(11)), project=SPEC)
    assert listed(desk, capsys, [spec]) == {}


def test_an_open_spec_topic_blocks_and_a_merged_one_is_not_counted(desk, capsys):
    changes = [
        change(201, "login", day=3, footers=tfs(11, 12)),
        on(change(202, "srs", day=3, footers=tfs(11), merged=False), project=SPEC),
        on(change(203, "srs2", day=3, footers=tfs(12)), project=SPEC),
    ]
    found = listed(desk, capsys, changes, {11: task(), 12: task()})
    assert set(found) == {12} and found[12][1] == "1"


# --------------------------------------------------------------------------- idle time


def test_recent_activity_waits_for_the_setting(desk, capsys):
    changes = [change(201, "login", day=15, footers=tfs(11))]  # merged 4 days 7 h earlier
    assert listed(desk, capsys, changes) == {}
    assert desk.run("--days", "4") == 0
    assert set(rows(capsys.readouterr().out)) == {11}
    assert desk.run("--days", "5") == 0
    assert rows(capsys.readouterr().out) == {}


def test_a_reopened_task_waits_again(desk, capsys):
    items = {11: [*task("Closed", 4), upd(3, 19, System__State=ch("Closed", "Active"))]}
    assert listed(desk, capsys, [change(201, "login", day=3, footers=tfs(11))], items) == {}


def later(number, text, tag):
    return msg(number, gt(19, "12:00:00"), text, AUTHOR, 1, tag)


LATE = {
    "upload": ("Uploaded patch set 1.", gerrit.TAG_UPLOAD),
    "abandon": ("Abandoned", gerrit.TAG_ABANDON),
    "restore": ("Restored", gerrit.TAG_RESTORE),
    "wip": ("Set Work In Progress", gerrit.TAG_WIP),
    "ready": ("Set Ready For Review", gerrit.TAG_READY),
    "merge": ("Change has been successfully merged", gerrit.TAG_MERGED),
}


@pytest.mark.parametrize("kind", LATE)
def test_each_kind_of_activity_restarts_the_wait(desk, capsys, kind):
    """The second change was abandoned on day 3; one event more happened on day 19."""
    second = abandoned(202, "login-2", day=3, footers=tfs(11))
    if kind == "upload":
        for revision in second["revisions"].values():
            revision["created"] = gt(19, "12:00:00")
    second["messages"].append(later("late", *LATE[kind]))
    changes = [change(201, "login", day=3, footers=tfs(11)), second]
    assert listed(desk, capsys, changes) == {}


def test_a_comment_is_not_activity(desk, capsys):
    data = change(201, "login", day=3, footers=tfs(11))
    data["messages"].append(later("late", "Patch Set 1:\n\n(1 comment)", None))
    assert set(listed(desk, capsys, [data])) == {11}


def test_the_submit_time_counts_without_a_merge_message(desk, capsys):
    data = change(201, "login", day=3, footers=tfs(11))
    data["messages"] = [m for m in data["messages"] if m.get("tag") != gerrit.TAG_MERGED]
    data["submitted"] = gt(19, "12:00:00")
    assert listed(desk, capsys, [data]) == {}


class Server:
    """Gerrit's search by update time, as `land` uses it."""

    def __init__(self, changes):
        self.changes = changes

    def __call__(self, path):
        if path == gerrit.VERSION_PATH:
            return reply("3.9.1")
        (query,) = parse_qs(urlsplit(path).query)["q"]
        after, before = re.findall(r'"(\S+ \S+)[^"]*"', query)
        return reply([c for c in self.changes if after <= c["updated"][:19] <= before])


def day(n):
    return datetime(2026, 12, n, tzinfo=UTC)


def land_window(desk, changes, after, before, query=""):
    with LandingStore.open(desk.store, clock=desk.clock) as store:
        gerrit.ingest(store, Server(changes), day(after), day(before), query)


def test_idle_time_ends_with_the_landed_gerrit_window(desk, capsys):
    """An open change uploaded after the window is unknown, however late the landing ran."""
    changes = [
        change(201, "login", day=3, footers=tfs(11)),
        change(202, "ui", day=10, footers=tfs(11), merged=False),
    ]
    desk.land({11: task()}, None)
    land_window(desk, changes, 1, 5)
    assert desk.run() == 0
    out = capsys.readouterr().out
    assert rows(out) == {} and "landed up to 2026-12-05T00:00:00Z, 15 days ago" in out
    land_window(desk, changes[:1], 5, 20)
    assert desk.run() == 0
    captured = capsys.readouterr()
    assert set(rows(captured.out)) == {11} and "no landing asked" not in captured.err
    window = "last updated before 2026-12-01T00:00:00Z or after 2026-12-20T00:00:00Z can be"
    assert window in captured.out and "long before" not in captured.err


def test_a_window_that_ends_before_its_landing_is_reported(desk, capsys):
    """202 was uploaded in the window but touched after it, so Gerrit didn't return it."""
    touched = change(202, "ui", day=4, footers=tfs(11), merged=False)
    touched["updated"] = gt(18, "12:00:00")
    desk.land({11: task()}, None)
    land_window(desk, [change(201, "login", day=3, footers=tfs(11)), touched], 1, 15)
    assert desk.run() == 0
    captured = capsys.readouterr()
    assert set(rows(captured.out)) == {11}
    assert "or after 2026-12-15T00:00:00Z can be missing" in captured.out
    assert "end at 2026-12-15T00:00:00Z, long before the last landing" in captured.err


@pytest.mark.parametrize(("wide", "since"), [((8, 20), "2026-12-08"), ((1, 6), "2026-12-01")])
def test_only_landings_with_the_last_query_say_what_is_landed(desk, capsys, wide, since):
    desk.land({11: task()}, None)
    land_window(desk, [change(201, "login", day=3, footers=tfs(11))], 1, 20, "project:a")
    land_window(desk, [], *wide, "(project:a OR project:b)")
    assert desk.run() == 0
    captured = capsys.readouterr()
    assert f"last updated before {since}T00:00:00Z or after 2026-12-{wide[1]:02d}" in captured.out
    assert "1 landings used another gerrit-query" in captured.err
    assert set(rows(captured.out)) == ({11} if wide[1] == 20 else set())


def test_a_gap_between_gerrit_windows_is_reported(desk, capsys):
    changes = [change(201, "login", day=3, footers=tfs(11))]
    desk.land({11: task()}, None)
    land_window(desk, changes, 15, 20)
    land_window(desk, changes, 1, 5)
    assert desk.run() == 0
    err = capsys.readouterr().err
    assert "from 2026-12-05T00:00:00Z to 2026-12-15T00:00:00Z" in err


def test_an_open_follow_up_under_the_same_string_blocks(desk, capsys):
    """It starts after the reuse gap, so it is a topic of its own, without a footer."""
    first_use = change(201, "login", day=1, footers=tfs(11))
    follow_up = change(202, "login", day=12, merged=False)
    assert listed(desk, capsys, [first_use, follow_up]) == {}
    other = {**follow_up, "_number": 203}
    other["revisions"] = change(203, "login", day=12, footers=tfs(12))["revisions"]
    desk.now += timedelta(hours=1)
    # Once it names another Task it no longer blocks this one.
    assert set(listed(desk, capsys, [change(202, "login", day=12), other])) == {11}


def test_what_the_list_cannot_see_is_reported(desk, capsys):
    changes = [
        change(201, "login", day=3, footers=tfs(11, 77)),
        change(202, "ui", day=3, footers=("TFS: 11",), merged=False),
    ]
    desk.land({11: task()}, changes)
    assert desk.run() == 0
    err = capsys.readouterr().err
    assert "problems in reading and linking reviews: 1;" in err
    assert "not landed, so they can't be listed: 77" in err
    assert f"spec-repo {SPEC}: no landed change is in it" in err


def test_only_the_named_settings_are_used(desk, capsys):
    desk.settings(label_rules=desk.dir / "gone.json")
    changes = [on(change(201, "srs", day=3, footers=tfs(11)), project=SPEC)]
    desk.land({11: task()}, changes)
    assert desk.run() == 0
    out = capsys.readouterr().out
    assert set(rows(out)) == {11} and "No spec-repo is set" in out


def test_idle_time_ends_at_the_older_landing(desk, capsys):
    """Gerrit was landed on the 20th, ADO ten days later: reviews since then are unknown."""
    desk.land({}, [change(201, "login", day=15, footers=tfs(11))])
    desk.now = LANDED + timedelta(days=10)
    desk.land({11: task()}, None)
    assert desk.run() == 0
    out = capsys.readouterr().out
    assert rows(out) == {}
    assert "Gerrit changes landed up to 2026-12-20T00:00:00Z, 10 days ago." in out
    assert "Work items landed up to 2026-12-30T00:00:00Z, 0 h ago." in out


def test_as_of_reads_the_store_as_it_was(desk, capsys):
    changes = [change(201, "login", day=3, footers=tfs(11))]
    assert set(listed(desk, capsys, changes)) == {11}
    desk.now += timedelta(days=1)
    desk.land({11: task("Closed")}, changes)
    assert desk.run() == 0
    assert rows(capsys.readouterr().out) == {}
    desk.settings(as_of="2026-12-20T12:00:00Z")
    assert desk.run() == 0
    assert set(rows(capsys.readouterr().out)) == {11}


# ---------------------------------------------------------------------------- reverts


def test_a_reverted_change_is_shown(desk, capsys):
    fix = change(201, "login", day=3, footers=tfs(11))
    undo = revert(202, fix, day=4)  # from another topic, without a footer
    assert listed(desk, capsys, [fix, undo])[11][1:3] == ["1", "1"]


def test_a_reverted_revert_brings_the_change_back(desk, capsys):
    fix = change(201, "login", day=3, footers=tfs(11))
    undo = revert(202, fix, day=4)
    redo = revert(203, undo, day=5, topic="redo")
    assert listed(desk, capsys, [fix, undo, redo])[11][1:3] == ["1", "0"]


def test_a_revert_picked_to_another_branch_leaves_this_one_alone(desk, capsys):
    fix = change(201, "login", day=3, footers=tfs(11))
    changes = [
        fix,
        on(revert(202, fix, day=4), branch="rel-5.2"),
        on(revert(203, fix, day=4, topic="fork"), project="platform/fork"),
    ]
    assert listed(desk, capsys, changes)[11][1:3] == ["1", "0"]


def test_an_open_revert_has_undone_nothing(desk, capsys):
    fix = change(201, "login", day=3, footers=tfs(11))
    undo = revert(202, fix, day=4, merged=False)
    assert listed(desk, capsys, [fix, undo])[11][1:3] == ["1", "0"]


# ----------------------------------------------------------------------------- output


def test_longest_idle_first_and_no_names_or_titles(desk, capsys):
    changes = [
        change(201, "a", day=6, footers=tfs(11)),
        change(202, "b", day=4, footers=tfs(12)),
    ]
    desk.land({11: task(), 12: task()}, changes)
    before = desk.store.read_bytes()
    assert desk.run() == 0
    out = capsys.readouterr().out
    assert list(rows(out)) == [12, 11]
    assert not [s for s in (*SECRETS, "secret title", "login") if s in out]
    assert desk.store.read_bytes() == before


def test_output_file_is_replaced_only_on_request(desk, capsys):
    desk.land({11: task()}, [change(201, "a", day=6, footers=tfs(11))])
    out = desk.dir / "finished.md"
    assert desk.run("-o", str(out)) == 0
    assert set(rows(out.read_text())) == {11}
    assert desk.run("-o", str(out)) == 2
    assert "--overwrite" in capsys.readouterr().err
    assert desk.run("-o", str(out), "--overwrite") == 0
    assert desk.run("-o", str(desk.store), "--overwrite") == 2
    assert desk.run("-o", str(desk.conf), "--overwrite") == 2


def test_both_sources_are_needed(desk, capsys):
    desk.land({11: task()}, None)
    assert cli.main(["finished", "--normalize-options", str(desk.conf)]) == 2
    assert "holds nothing from gerrit" in capsys.readouterr().err


@pytest.mark.parametrize("days", ["-1", "x", "1.5"])
def test_days_must_be_a_whole_number(desk, days):
    with pytest.raises(SystemExit):
        desk.run(f"--days={days}")
