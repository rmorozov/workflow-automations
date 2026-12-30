"""The first-run guide's starter files are read by the commands they are for, and the
block that prepares the output for sharing keeps names, topics and small cells out."""

import importlib.util
import json
import re
import shutil
import subprocess
import sys
import time
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace as NS

import pytest

from workflow_automations.ado_common import options
from workflow_automations.cycle_time import cli, landing, normalizing, store
from workflow_automations.cycle_time.store import LandingStore

GUIDES = Path(__file__).parents[2] / "docs" / "guides"
STARTER = GUIDES / "cycle-time-first-run"
GUIDE = (GUIDES / "cycle-time-first-run.md").read_text(encoding="utf-8")
NOW = datetime(2026, 12, 28, tzinfo=UTC)


@pytest.fixture
def work(tmp_path, monkeypatch):
    """The starter files as a reader fills them in, in ``work/`` of the current directory."""
    shutil.copytree(STARTER, tmp_path / "work", ignore=shutil.ignore_patterns("__pycache__"))
    for path in (tmp_path / "work").iterdir():
        text = path.read_text().replace("CHANGE-ME=review", "10=review")
        path.write_text(text.replace("CHANGE-ME", "example"))
    monkeypatch.chdir(tmp_path)
    return tmp_path / "work"


def uncomment(path, *keys):
    text = path.read_text()
    for key in keys:
        text, count = re.subn(rf"(?m)^# ({key} = )", r"\1", text)
        assert count == 1, key
    path.write_text(text)


def land_settings(path):
    args, _ = options.parse(landing._parser()[0], ["land", "--options", str(path)])
    return landing.settings_from(args, NOW)


def normalize_settings(path):
    args, _ = options.parse(normalizing._parser(), ["normalize", "--options", str(path)])
    return args, normalizing.settings_from(args)


def run_block(work, marker):
    """Run the guide's one shell block that holds ``marker``, with this Python."""
    blocks = re.findall(r"```bash\n(.*?)```", GUIDE, re.S)
    (block,) = [b for b in blocks if marker in b]
    (work.parent / "python").symlink_to(sys.executable)
    subprocess.run(
        ["bash", "-euc", f'PATH="{work.parent}:$PATH"\n{block}'], check=True, cwd=work.parent
    )


def test_starter_files_configure_the_three_servers(work):
    settings = land_settings(work / "land.conf")
    assert settings.gerrit.auth == "kerberos"
    assert settings.pipelines.definitions == [10]
    assert settings.work_items is not None and settings.logs is None
    args, normalize = normalize_settings(work / "normalize.conf")
    assert args.store == settings.store
    normalizing.check_gate(normalize)
    assert len(normalize.labels["mandatory"]) == 2


def test_the_commented_settings_are_valid_too(work):
    land, normalize = work / "land.conf", work / "normalize.conf"
    land.write_text(land.read_text().replace("gerrit-auth = kerberos\n", ""))
    uncomment(land, "gerrit-auth", "gerrit-user", "gerrit-password-file", "ado-query", "cert-dir")
    uncomment(land, "share-root", "log-rules")
    normalize.write_text(normalize.read_text().replace("[example]", "[1000]"))
    uncomment(normalize, "ci-account", "log-rules")
    (work / "certs").mkdir()
    (work / "gerrit-password").write_text("synthetic\n")
    settings = land_settings(land)
    assert settings.gerrit.auth == "basic" and settings.logs is not None
    args, checked = normalize_settings(normalize)
    assert args.ci_account == [1000] and checked.rules is not None


def test_an_unfilled_definition_is_refused(work):
    shutil.copy(STARTER / "land.conf", work)
    with pytest.raises(landing.SettingsError, match="mapped-runs-only"):
        land_settings(work / "land.conf")


@pytest.mark.skipif(sys.platform == "win32", reason="the guide's block is for a POSIX shell")
def test_the_sharing_block_keeps_names_and_small_cells_out(work, capsys):
    states = [(1, "Active", "2026-12-01T09:00:00Z"), (2, "Closed", "2026-12-02T09:00:00Z")]

    def item(number, team, kind="Task"):
        return {
            "id": number,
            "type": kind,
            "team": team,
            "title": "SECRET title",
            "states": [{"rev": r, "state": s, "at": at} for r, s, at in states],
        }

    items = [item(i, "SECRET\\Big: team") for i in range(2, 7)]
    items += [item(i, "SECRET\\Small") for i in range(7, 11)] + [item(1, "SECRET\\One")]
    topic = {
        "id": "topic-201",
        "name": "SECRET-topic",
        "wi_ids": [1],
        "links": [{"wi_id": 1, "link_source": "footer", "confidence": "high"}],
        "changes": [],
        "builds": [
            {
                "id": 7000 + n,
                "queued_at": "2026-12-01T10:00:00Z",
                "tested_links": [{"change": 201, "link_source": source}] if source else [],
            }
            for n, source in enumerate(("footer", "time", None))
        ],
    }
    data = {
        "schema": "workflow-automations/cycle-time-input",
        "version": 1,
        "as_of": "2026-12-03T00:00:00Z",
        "work_items": items,
        "topics": [topic],
    }
    (work / "input.json").write_text(json.dumps(data))
    (command,) = set(re.findall(r"(?m)^cycle-time (trend .*\\\n.*?)(?: +#.*)?$", GUIDE))
    assert cli.main(command.replace("\\\n", "").replace("2026-03", "2026-10").split()) == 0
    (work / "summary.txt").write_text("work items: 9\n")
    (work / "normalize.log").write_text(
        "warning: build 7001: topic 'SECRET-a' matches no change; left out\n"
        'warning: build 7002: topic "SECRET\'s" matches no change; left out\n'
    )
    run_block(work, "> work/share.txt")
    shared = (work / "share.txt").read_text()
    assert "SECRET" not in shared
    assert "2 warning: build N: topic (text) matches no change; left out" in shared
    # The teams of four and of one item have no part of their own.
    assert re.findall(r"(?m)^## (.*)$", shared) == ["T1", "All teams"]
    assert "| 2026-12 | 5 | 24.0 |" in shared
    assert "{'build-run-id': 1, 'by time only': 1, 'no CI comment': 1}" in shared
    assert "work item links: {'footer': 1}" in shared


# --------------------------------------------------------------------- history.py

STORE = Path("work/landing.sqlite")


class Servers:
    """ADO and Gerrit without any data; they remember what they were asked."""

    def __init__(self):
        self.items, self.builds, self.reviews = [], [], []
        self.missing, self.down = set(), lambda source, what: False

    def ask(self, source, what):
        if self.down(source, what):
            raise OSError("server says SECRET")
        getattr(self, source).append(what)

    def get_updates(self, id, project=None, top=None, skip=None):
        self.ask("items", id)
        if id in self.missing:
            raise RuntimeError(f"TF401232: Work item {id} does not exist.")
        return []

    def query_by_id(self, id):
        raise AssertionError("the weekly query ran")

    def get_builds(self, project, *, min_time, max_time, **kwargs):
        self.ask("builds", (min_time, max_time))
        return []

    def gerrit(self, path):
        if path.startswith("/changes/"):
            self.ask("reviews", path)
        body = b'"3.9.1"' if "version" in path else b"[]"
        return landing.gerrit.Response(200, "application/json", body)

    def clients(self, url, cert_dir):
        me = self
        return nullcontext(
            NS(get_work_item_tracking_client=lambda: me, get_build_client=lambda: me)
        )


@pytest.fixture
def servers(work, monkeypatch):
    servers = Servers()
    # By default the store's clock is later than every window of the tests.
    monkeypatch.setattr(store, "_utc_now", lambda: datetime(2027, 6, 1, tzinfo=UTC))
    monkeypatch.setattr(landing, "ado_clients", servers.clients)
    monkeypatch.setattr(landing, "gerrit_transport", lambda s, c: nullcontext(servers.gerrit))
    (work / "all-ids.txt").write_text("1\n2\n")
    return servers


def history(servers, *argv, now=datetime(2026, 12, 10, tzinfo=UTC), common=None):
    """Run history.py; returns its exit code and how many builds, reviews and items it asked
    for (one request per month for the first two)."""
    spec = importlib.util.spec_from_file_location("history", "work/history.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.AGENTS_COMMON = common or module.AGENTS_COMMON
    servers.items, servers.builds, servers.reviews = [], [], []
    try:
        code = module.main(argv, now if callable(now) else lambda: now)
    except SystemExit as exc:
        code = exc.code
    return code, len(servers.builds), len(servers.reviews), len(servers.items)


def test_history_lands_every_month_and_item_once(work, servers, capsys):
    (work / "all-ids.txt").write_text("".join(f"{i}\r\n" for i in range(450, 0, -1)) + "\n# x")
    assert history(servers) == (0, 12, 12, 450)
    assert "landing from 2026-01-01; compare months from 2026-03" in capsys.readouterr().out
    windows = servers.builds
    assert windows[0][0] == datetime(2025, 12, 31, tzinfo=UTC)
    assert all(later[0] < earlier[1] for earlier, later in zip(windows, windows[1:], strict=False))
    assert windows[-1][1] == datetime(2026, 12, 10, tzinfo=UTC)
    # Only the running month is asked for again; once it is over, all of it.
    assert history(servers) == (0, 0, 0, 0)
    assert history(servers, now=datetime(2026, 12, 20, tzinfo=UTC)) == (0, 1, 1, 0)
    assert history(servers, now=datetime(2027, 1, 2, tzinfo=UTC)) == (0, 2, 2, 0)


def test_history_repeats_only_what_failed_or_is_new(work, servers, capsys):
    (work / "all-ids.txt").write_text("".join(f"{i}\n" for i in range(1, 451)))
    march = "2026-02-28"
    servers.down = lambda source, what: (
        what == 7 if source == "items" else source == "reviews" and march in what
    )
    assert history(servers)[:3] == (1, 12, 11)
    shown = capsys.readouterr()
    assert "2 chunks failed" in shown.err and "SECRET" not in shown.out + shown.err
    assert "SECRET" in (work / "history.log").read_text()
    servers.down = lambda source, what: False
    # An ID taken out doesn't move the others into chunks that are landed again.
    (work / "all-ids.txt").write_text("".join(f"{i}\n" for i in (*range(1, 451), 900) if i != 7))
    assert history(servers) == (0, 0, 1, 200)
    assert servers.items == [*(i for i in range(1, 201) if i != 7), 900]


def test_history_can_read_everything_again_and_go_on_after_a_failure(work, servers, monkeypatch):
    (work / "all-ids.txt").write_text("".join(f"{i}\n" for i in range(1, 401)))
    clock = datetime(2026, 12, 1, 9, tzinfo=UTC)
    monkeypatch.setattr(store, "_utc_now", lambda: clock)
    assert history(servers, now=clock)[3] == 400
    clock = datetime(2027, 3, 15, 9, tzinfo=UTC)
    servers.down = lambda source, what: what == 300
    again = ("--again-since", "2027-03-15")
    assert history(servers, *again, now=clock) == (1, 15, 15, 299)
    servers.down = lambda source, what: False
    assert history(servers, *again, now=clock) == (0, 0, 0, 200) and servers.items[0] == 201
    assert history(servers, *again, now=clock) == (0, 0, 0, 0)
    assert history(servers, "--again-since", "2027-03-17", now=clock)[0] == 2
    # Access that came later on the same day.
    clock = datetime(2027, 3, 15, 15, tzinfo=UTC)
    afternoon = ("--again-since", "2027-03-15T14:00+00:00")
    assert history(servers, *afternoon, now=clock) == (0, 15, 15, 400)


@pytest.mark.skipif(sys.platform == "win32", reason="needs time.tzset")
def test_history_reads_again_since_in_local_time(work, servers, monkeypatch):
    monkeypatch.setenv("TZ", "UTC-8")  # POSIX for 8 hours ahead of UTC
    time.tzset()
    try:
        clock = datetime(2026, 12, 9, 17, tzinfo=UTC)  # 01:00 on the 10th
        monkeypatch.setattr(store, "_utc_now", lambda: clock)
        assert history(servers, now=clock) == (0, 12, 12, 2)
        assert history(servers, "--again-since", "2026-12-10", now=clock) == (0, 0, 0, 0)
    finally:
        monkeypatch.undo()
        time.tzset()


def test_history_starts_over_for_new_settings_or_a_new_store(work, servers):
    conf = work / "land.conf"
    text = conf.read_text().replace("definition = [10=review]", "definition: [10=review]")
    conf.write_text(text + " ado-query = [weekly]\n")  # must not run with the chunks
    assert history(servers) == (0, 12, 12, 2)
    conf.write_text(conf.read_text().replace("projects:example/", "projects:other/"))
    assert history(servers) == (0, 0, 12, 0)
    conf.write_text(conf.read_text().replace("[10=review]", "[10=review, 11=review]"))
    assert history(servers) == (0, 12, 0, 0)
    conf.write_text(conf.read_text() + "extra-field = [Custom.New]\n")
    assert history(servers) == (0, 0, 0, 2)
    for key, asked in (
        ("pipelines-project", (0, 12, 0, 0)),
        ("ado-project", (0, 0, 0, 2)),
        ("gerrit-url", (0, 0, 12, 0)),
    ):
        old = re.search(rf"(?m)^{key} = (.*)$", conf.read_text())
        conf.write_text(conf.read_text().replace(old[0], old[0].replace("example", "other")))
        assert history(servers) == asked, key
    conf.write_text(conf.read_text().replace("mapped-runs-only = true\n", ""))
    assert history(servers) == (0, 12, 0, 0)
    conf.write_text(conf.read_text().replace("store = work/landing", "store = work/other"))
    assert history(servers) == (0, 12, 12, 2)
    conf.write_text(conf.read_text().replace("store = work/other", "store = work/landing"))
    assert history(servers) == (0, 0, 0, 0)
    STORE.unlink()
    LandingStore.create(STORE).close()  # as `item` does
    assert history(servers) == (0, 12, 12, 2)


def test_history_asks_again_for_items_that_ado_did_not_return(work, servers, capsys):
    servers.missing = {2}
    assert history(servers)[0] == 0
    assert "ADO did not return 1 work items" in capsys.readouterr().out
    assert "not returned by ADO: 2\n" in (work / "history.log").read_text()
    servers.missing = set()
    assert history(servers) == (0, 0, 0, 1)
    assert "did not return" not in capsys.readouterr().out


def test_history_stops_when_everything_fails_and_refuses_unusable_settings(work, servers):
    servers.down = lambda source, what: True
    assert "three failures in a row" in history(servers)[0]
    for common in ("CHANGE-ME", "2027-01", "2025-13"):
        assert history(servers, common=common)[0] == 2
    ids, conf = work / "all-ids.txt", work / "land.conf"
    conf.write_text(conf.read_text().replace("gerrit-query = ", "gerrit-query = after:2026-01-01 "))
    assert history(servers)[0] == 2
    conf.write_text(conf.read_text().replace("after:2026-01-01 ", ""))
    servers.down = lambda source, what: False
    ids.write_text("\n")
    assert history(servers)[0] == 2
    ids.write_text("1\n")
    assert history(servers)[0] == 0


def test_history_counts_failures_in_a_row_only(servers):
    servers.down = lambda source, what: source == "builds" and what[0].month % 2 == 0
    assert history(servers)[0] == 1


def test_history_sees_a_review_that_moves_while_it_runs(servers):
    ticks = iter(datetime(2026, 12, 10, 9, minute, tzinfo=UTC) for minute in range(60))
    assert history(servers, now=lambda: next(ticks))[0] == 0
    assert servers.builds[-1][1] > datetime(2026, 12, 10, 9, 10, tzinfo=UTC)


def test_history_does_not_trust_a_window_that_ended_after_its_run(servers, monkeypatch):
    clock = datetime(2026, 12, 10, tzinfo=UTC)
    monkeypatch.setattr(store, "_utc_now", lambda: clock)
    assert history(servers, now=datetime(2027, 1, 1, tzinfo=UTC))[0] == 0
    assert history(servers, now=datetime(2027, 1, 1, tzinfo=UTC)) == (0, 2, 2, 0)


# --------------------------------------------------------------------- check.py


@pytest.fixture
def check(work):
    spec = importlib.util.spec_from_file_location("check", work / "check.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    def run(*args):
        sys.argv = ["check.py", *args]
        return module.main()

    return run


def checked_input(plain=60):
    """``plain`` ordinary Tasks, and one of each awkward kind."""

    def event(kind, hour):
        return {"kind": kind, "at": f"2026-12-01T{hour:02}:00:00Z"}

    items, topics = [], []

    def add(*ends, active=8, times=1, builds=1):
        number = len(items) + 1
        states = [("Active", active)] if active else []
        states += [("Closed", 20)] + [("Active", 21), ("Closed", 22)] * (times - 1)
        items.append(
            {
                "id": number,
                "type": "Task",
                "states": [event(s, h) | {"state": s} for s, h in states],
            }
        )
        for end in ends:
            change = {"number": 1000 + len(topics), "repo": "r", "branch": "main"}
            change["events"] = [event("patchset", 9), *([event(end, 12)] if end else [])]
            topics.append({"wi_ids": [number], "changes": [change], "builds": [{}] * builds})

    for _ in range(plain):
        add("merged")
    add()
    add("merged", None)
    add("merged", "merged")
    add("abandoned")
    add("merged", builds=0)
    add("merged", times=2)
    add("merged", active=10)
    add("merged", "merged")
    topics[-1]["changes"][0]["branch"] = "release"
    topics[-2]["changes"] += topics.pop()["changes"]
    add("merged")
    topics[-1]["changes"][0]["events"][-1]["at"] = "2026-12-03T09:00:00Z"  # after the close
    topics[0]["wi_ids"] = []
    topics[1]["wi_ids"] = [2, 3]
    return {"work_items": items, "topics": topics}


def test_check_picks_every_awkward_case_and_plain_ones(work, check, capsys):
    (work / "input.json").write_text(json.dumps(checked_input()))
    assert check() == 0
    assert len((work / "check.tsv").read_text().splitlines()) == 51
    lines = [line.split("\t") for line in (work / "check.tsv").read_text().splitlines()[1:]]
    kinds = [line[0] for line in lines]
    assert (kinds.count("work item"), kinds.count("review")) == (35, 15)
    assert {line[2] for line in lines} == {
        "no review",
        "closed while a review was open",
        "several topics",
        "several branches",
        "a review was abandoned",
        "no CI run",
        "closed more than once",
        "never Active, or code before it",
        "plain",
        "no work item",
        "several work items",
    }
    assert ["review", "1000", "no work item", "work items: none", "", ""] in lines
    closed_early = [line[3] for line in lines if line[2] == "closed while a review was open"]
    assert len(closed_early) == 2 and any("open;" in says for says in closed_early)
    assert check() == 1  # never over the answers
    assert "exists" in capsys.readouterr().err


def test_check_counts_the_answers_without_quoting_them(work, check, capsys):
    (work / "input.json").write_text(json.dumps(checked_input(plain=2)))
    check()
    head, *lines = (work / "check.tsv").read_text().splitlines()
    for index, answer in enumerate(["y", "N\tSECRET", "Yes"]):
        lines[index] = lines[index].rstrip("\t") + f"\t{answer}"
    (work / "check.tsv").write_text("\n".join([head, *lines]))
    capsys.readouterr()
    assert check("--score") == 1
    out = capsys.readouterr().out
    assert "SECRET" not in out
    assert out.splitlines()[-1].split() == ["2", "1", str(len(lines) - 3), "all"]


def test_another_seed_picks_other_items(work, check):
    (work / "input.json").write_text(json.dumps(checked_input(plain=400)))
    picked = []
    for seed in "12":
        check("--seed", seed)
        rows = (work / "check.tsv").read_text().splitlines()[1:]
        picked.append({tuple(r.split("\t")[:2]) for r in rows if "\tplain\t" in r})
        (work / "check.tsv").unlink()
    assert len(picked[0] & picked[1]) < 10


def test_the_score_prints_nothing_typed_into_the_table(work, check, capsys):
    (work / "input.json").write_text(json.dumps(checked_input(plain=2)))
    check()
    head, first, second, *_ = (work / "check.tsv").read_text().splitlines()
    first = first.rstrip("\t") + "\tn\tfooter wrong,\nask SECRET M\u00fcller"
    second = second.replace("\tplain", "\tplain SECRET").replace("no ", "no SECRET ")
    for encoding in ("cp1252", "utf-16", "utf-8-sig"):
        (work / "check.tsv").write_bytes("\n".join([head, first, second]).encode(encoding))
        capsys.readouterr()
        assert check("--score") == 1
        out = capsys.readouterr().out
        assert "SECRET" not in out and "other rows" in out
        assert out.splitlines()[-1].split() == ["0", "1", "2", "all"]
    (work / "check.tsv").write_text("kind;number\nreview;SECRET\n")
    assert check("--score") == 2
    captured = capsys.readouterr()
    assert "SECRET" not in captured.out + captured.err
