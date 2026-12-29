"""`cycle-time land`: one options file, four sources, each landed on its own (CT-026)."""

import http.server
import io
import json
import subprocess
import sys
import textwrap
import threading
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace as NS

import pytest
from test_ado_ingest import UID_SRS, FakeAdo
from test_gerrit import FakeGerrit, wip_change
from test_pipelines import FakeBuildClient, run_json

from workflow_automations.cycle_time import cli, landing
from workflow_automations.cycle_time.ingest import ado, gerrit, logs, pipelines
from workflow_automations.cycle_time.store import LandingStore

NOW = datetime(2026, 12, 10, tzinfo=UTC)
PASSWORD = "synthetic-http-password"
RULES = {
    "zone": "Europe/Berlin",
    "dir_template": "{build_number}",
    "manifest_glob": "manifest*.json",
    "tools": [
        {
            "name": "build",
            "glob": "build*.log",
            "start": r"^\[(?P<ts>[^\]]+)\] start",
            "finish": r"^\[(?P<ts>[^\]]+)\] end",
        }
    ],
}
ADAPTER_SOURCE = {
    "work-items": ado.SOURCE,
    "gerrit": gerrit.SOURCE,
    "pipelines": pipelines.SOURCE,
    "logs": logs.SOURCE,
}


class World:
    """Fakes for the three servers and a share on disk; each can be broken."""

    def __init__(self, tmp_path, monkeypatch):
        self.dir = tmp_path
        self.store = tmp_path / "landing.sqlite"
        self.broken = set()
        self.connections = []
        self.ado = FakeAdo()
        self.runs = [
            run_json(1, 10, "review", "1.2.999.1"),
            run_json(2, 12, "nightly", "1.2.3.4", minutes=5),
            run_json(3, 77, "docs", "docs-3", minutes=6),
        ]
        (tmp_path / "ids.txt").write_text("11\n13\n")
        (tmp_path / "spec_items.tsv").write_text(f"uid\tado_id\n{UID_SRS}\t501\n")
        (tmp_path / "password").write_text(PASSWORD + "\n")
        (tmp_path / "rules.json").write_text(json.dumps(RULES))
        self.share = tmp_path / "share"
        for number in ("1.2.999.1", "1.2.3.4"):
            (self.share / number).mkdir(parents=True)
            (self.share / number / "build.log").write_text(
                "[2026-12-01 10:03:00] start\n[2026-12-01 10:20:00] end\n"
            )
        (self.share / "1.2.3.4" / "manifest.json").write_text('{"repos": {}}')
        monkeypatch.setattr(landing, "ado_clients", self.ado_clients)
        monkeypatch.setattr(landing, "gerrit_transport", self.gerrit_transport)

    def _check(self, name):
        self.connections.append(name)
        if name in self.broken:
            raise ConnectionError(f"{name} is\ndown")

    @contextmanager
    def ado_clients(self, url, cert_dir):
        def wit():
            self._check("work-items")
            return self.ado

        def build():
            self._check("pipelines")
            self.builds = FakeBuildClient(self.runs)
            return self.builds

        yield NS(get_work_item_tracking_client=wit, get_build_client=build)

    @contextmanager
    def gerrit_transport(self, settings, cert_dir):
        self._check("gerrit")
        self.gerrit = FakeGerrit([[wip_change()]])
        yield self.gerrit

    def values(self, **changes):
        values = {
            "since": "2026-12-01T00:00:00+01:00",
            "until": "2026-12-09T00:00:00Z",
            "ado-url": "https://ado.example.test/coll",
            "ado-project": "Platform",
            "ado-ids": self.dir / "ids.txt",
            "ado-query": ["q-tasks"],
            "spec-items": self.dir / "spec_items.tsv",
            "origin-date-field": "Custom.OriginDate",
            "extra-field": ["Custom.One", "Custom.Two"],
            "gerrit-url": "https://gerrit.example.test",
            "gerrit-query": "project:platform/kernel",
            "gerrit-user": "robot",
            "gerrit-password-file": self.dir / "password",
            "pipelines-project": "Platform",
            "definition": ["10=review", "nightly=nightly"],
            "share-root": self.share,
            "log-rules": self.dir / "rules.json",
        }
        values.update({k.replace("_", "-"): v for k, v in changes.items()})
        return {k: v for k, v in values.items() if v is not None}

    def flags(self, **changes):
        out = []
        for key, value in self.values(**changes).items():
            for item in value if isinstance(value, list) else [value]:
                out += [f"--{key}", str(item)]
        return out

    def options_file(self, **changes):
        lines = []
        for key, value in self.values(**changes).items():
            text = f"[{', '.join(value)}]" if isinstance(value, list) else value
            lines.append(f"{key} = {text}\n")
        path = self.dir / "land.conf"
        path.write_text("".join(lines))
        return path

    def land(self, *argv, store=None):
        ticks = iter(range(10**6))
        return landing.main(
            ["land", "--store", str(store or self.store), *argv],
            clock=lambda: NOW + timedelta(seconds=next(ticks)),
        )

    def landed(self, store=None):
        with LandingStore.open(store or self.store, readonly=True) as opened:
            return [r.source for r in opened.runs()]

    def dump(self, store=None):
        out = io.BytesIO()
        with LandingStore.open(store or self.store, readonly=True) as opened:
            opened.dump(out)
        return out.getvalue().decode()


@pytest.fixture
def world(tmp_path, monkeypatch):
    return World(tmp_path, monkeypatch)


# ------------------------------------------------------------------------ landing


def test_one_options_file_lands_every_source(world, capsys):
    assert world.land("--options", str(world.options_file())) == 0
    out, err = capsys.readouterr()
    assert out.splitlines() == [
        "work-items: landed 5 work items, 5 new or changed",
        "gerrit: landed 1 changes from Gerrit 3.9.1",
        "pipelines: landed 3 runs",
        "logs: landed 2 runs walked, 2 log excerpts, 1 manifests",
    ]
    assert "1 runs not walked, their definitions have no --definition: 77 docs" in err
    assert world.landed() == list(ADAPTER_SOURCE.values())
    # The settings reached the adapters.
    with LandingStore.open(world.store, readonly=True) as store:
        params = {r.source: r.params for r in store.runs()}
        assert [int(r.object_id) for r in store.latest(ado.SOURCE, ado.KIND)] == [
            11, 12, 13, 501, 900,
        ]  # fmt: skip
        built = pipelines.read_builds(
            store,
            pipelines.DefinitionMap.from_mapping({"10": "review", "nightly": "nightly"}),
            logs.LogRules.from_mapping(RULES),
        )
    assert {"Custom.OriginDate", "Custom.One", "Custom.Two"} <= set(params["ado"]["fields"])
    assert params["gerrit"]["after"] == "2026-11-30T23:00:00Z"
    assert params["gerrit"]["before"] == "2026-12-09T00:00:00Z"
    assert params["gerrit"]["query"] == "project:platform/kernel"
    assert params["ado-pipelines"]["definitions"] is None
    assert [b.ts_source for b in built.builds] == ["log", "log", "ado_pipeline"]


def test_flags_and_options_file_give_the_same_store(world, tmp_path):
    first, second = tmp_path / "a.sqlite", tmp_path / "b.sqlite"
    assert world.land("--options", str(world.options_file()), store=first) == 0
    assert world.land(*world.flags(), store=second) == 0
    assert world.dump(first) == world.dump(second)


def test_written_options_run_the_same(world, tmp_path, capsys):
    written = tmp_path / "written.conf"
    first, second = tmp_path / "a.sqlite", tmp_path / "b.sqlite"
    assert world.land(*world.flags(), "--write-options", str(written), store=first) == 0
    assert not first.exists() and world.connections == []
    assert PASSWORD not in written.read_text()
    assert world.land(*world.flags(), store=first) == 0
    assert world.land("--options", str(written), store=second) == 0
    assert world.dump(first) == world.dump(second)


def test_write_options_without_settings_is_a_template(tmp_path):
    target = tmp_path / "new.conf"
    assert landing.main(["land", "--write-options", str(target)]) == 0
    text = target.read_text()
    assert "# gerrit-url =" in text and "# definition =" in text


def test_landing_again_adds_no_payloads(world):
    options = str(world.options_file())
    assert world.land("--options", options) == 0
    with LandingStore.open(world.store) as store:
        before = store._db.execute("SELECT COUNT(*) FROM payload").fetchone()
    assert world.land("--options", options) == 0
    with LandingStore.open(world.store) as store:
        assert store._db.execute("SELECT COUNT(*) FROM payload").fetchone() == before
        assert len(store.runs()) == 8


# ----------------------------------------------------------------------- failures


@pytest.mark.parametrize("name", ["work-items", "gerrit"])
def test_a_failed_source_leaves_the_others_landed(world, capsys, name):
    world.broken = {name}
    assert world.land("--options", str(world.options_file())) == 1
    out = capsys.readouterr().out
    assert f"{name}: FAILED, ConnectionError: {name} is down\n" in out
    assert out.count(": landed ") == 3
    assert world.landed() == [s for n, s in ADAPTER_SOURCE.items() if n != name]


def test_failed_pipelines_still_walk_the_runs_landed_earlier(world, capsys):
    options = str(world.options_file())
    assert world.land("--options", options, "--only", "pipelines") == 0
    world.broken = {"pipelines"}
    capsys.readouterr()
    assert world.land("--options", options) == 1
    out = capsys.readouterr().out
    assert "pipelines: FAILED, " in out and "logs: landed 2 runs walked" in out
    assert world.landed() == [pipelines.SOURCE, ado.SOURCE, gerrit.SOURCE, logs.SOURCE]


@pytest.mark.parametrize("state", ["missing", "empty"])
def test_an_unmounted_share_lands_nothing(world, capsys, state):
    share = world.dir / "mnt"
    if state == "empty":
        share.mkdir()
    assert world.land("--options", str(world.options_file(share_root=share))) == 1
    assert "logs: FAILED, " in capsys.readouterr().out
    assert logs.SOURCE not in world.landed() and len(world.landed()) == 3


def test_a_share_without_any_run_directory_lands_nothing(world, capsys):
    world.runs = [run_json(i, 10, "review", f"other-{i}", minutes=i) for i in range(1, 6)]
    assert world.land("--options", str(world.options_file())) == 1
    assert "logs: FAILED, OSError: none of 5 runs has a directory" in capsys.readouterr().out
    assert logs.SOURCE not in world.landed()
    # A few runs without one (canceled, still queued) are a fact worth landing.
    assert world.land(*world.flags(until="2026-12-01T09:03:00Z"), "--only", "logs") == 0


def test_every_source_failing_is_reported(world, capsys):
    world.broken = {"work-items", "gerrit", "pipelines"}
    missing = world.dir / "gone"
    assert world.land("--options", str(world.options_file(share_root=missing))) == 1
    assert capsys.readouterr().out.count("FAILED") == 4
    assert world.landed() == []


def test_a_failure_while_landing_rolls_back_only_its_source(world):
    world.runs[1]["id"] = "2"  # refused by the pipeline adapter
    assert world.land("--options", str(world.options_file())) == 1
    assert world.landed() == [ado.SOURCE, gerrit.SOURCE]  # no runs, so no logs to walk


def test_a_missing_sdk_fails_its_source_only(world, monkeypatch, capsys):
    @contextmanager
    def no_sdk(url, cert_dir):
        raise ModuleNotFoundError("No module named 'azure'")
        yield

    monkeypatch.setattr(landing, "ado_clients", no_sdk)
    assert world.land("--options", str(world.options_file())) == 1
    out = capsys.readouterr().out
    assert out.count("needs the 'cycle-time-ingest' extra") == 2
    assert "gerrit: landed" in out


# ---------------------------------------------------------------------- selection


def test_only_and_unconfigured_sources(world, capsys):
    assert world.land(*world.flags(), "--only", "gerrit") == 0
    assert world.connections == ["gerrit"]
    assert "pipelines: not run" in capsys.readouterr().out
    # Work items need no window.
    alone = ["--ado-url", "https://ado.example.test/coll", "--ado-query", "q-tasks"]
    assert world.land(*alone) == 0
    assert world.landed() == [gerrit.SOURCE, ado.SOURCE]


def test_since_in_days_counts_back_from_until(world):
    assert world.land(*world.flags(since="3d"), "--only", "gerrit") == 0
    with LandingStore.open(world.store, readonly=True) as store:
        assert store.runs()[0].params["after"] == "2026-12-06T00:00:00Z"


def test_logs_walk_only_runs_queued_in_the_window(world, capsys):
    assert world.land(*world.flags(), "--only", "pipelines") == 0
    flags = world.flags(since="2026-12-01T09:04:00Z")
    assert world.land(*flags, "--only", "logs") == 0
    assert "logs: landed 1 runs walked, 1 log excerpts, 1 manifests" in capsys.readouterr().out


def test_mapped_runs_only_filters_by_definition(world):
    flags = world.flags(definition=["12=nightly", "10=review"])
    assert world.land(*flags, "--mapped-runs-only", "--only", "pipelines") == 0
    assert world.builds.calls[0][1]["definitions"] == [10, 12]


# ----------------------------------------------------------------------- settings


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"since": "2026-12-01T00:00:00"}, "needs a zone"),
        ({"since": "last week"}, "is not an ISO 8601 time"),
        ({"since": "2026-12-10T00:00:00Z"}, "--since must be before --until"),
        ({"since": None}, "need --since"),
        ({"ado_url": None}, "--ado-url is required"),
        ({"ado_url": "https://bob:secret@ado.example.test"}, "must not hold a user name"),
        ({"ado_url": "https://bob:p/secret@ado.example.test"}, "must not hold a user name"),
        ({"gerrit_url": "https://bob:1#secret@gerrit.example.test"}, "must not hold a user name"),
        ({"gerrit_url": "https://gerrit.example.test:x"}, "must be an http or https URL"),
        ({"gerrit_url": "gerrit.example.test"}, "must be an http or https URL"),
        ({"gerrit_url": None}, "need --gerrit-url"),
        ({"gerrit_query": "after:2026-01-01"}, "time or limit term"),
        ({"gerrit_user": None}, "needs --gerrit-user"),
        ({"gerrit_auth": "kerberos"}, "don't go with kerberos"),
        ({"gerrit_page_size": 0}, "at least 1"),
        ({"definition": ["10"]}, "is not ID=KIND"),
        ({"definition": ["10=reviews"]}, "is not one of"),
        ({"definition": ["10=review", "10=guard"]}, "given twice"),
        ({"definition": None}, "logs need --definition"),
        ({"log_rules": None}, "both --share-root and --log-rules"),
        ({"extra_field": ["System.AssignedTo"]}, "identity fields"),
        ({"ado_ids": "no-such-file"}, "no-such-file"),
        ({"cert_dir": "no-such-dir"}, "is not a directory"),
    ],
)
def test_a_bad_setting_stops_before_any_request(world, capsys, changes, message):
    assert world.land("--options", str(world.options_file(**changes))) == 2
    err = capsys.readouterr().err
    assert message in err and "secret" not in err
    assert world.connections == [] and not world.store.exists()


def test_settings_that_run_nothing_are_refused(world, capsys):
    assert world.land("--ado-url", "https://ado.example.test/coll") == 2
    assert world.land() == 2
    assert world.land("--only", "gerrit") == 2
    err = capsys.readouterr().err
    assert "--ado-url needs" in err and "no source has settings" in err
    assert "--only gerrit needs --gerrit-url" in err


def test_mapped_runs_only_needs_ids(world, capsys):
    assert world.land(*world.flags(), "--mapped-runs-only") == 2
    assert "given by ID" in capsys.readouterr().err


@pytest.mark.parametrize(
    "text",
    ["[]", "{", '{"tools": []}']
    + [
        json.dumps({**RULES, key: value})
        for key, value in [
            ("dir_template", "{buildnumber}"),
            ("dir_template", "/abs/{id}"),
            ("dir_template", "{id"),
            ("dir_template", 5),
            ("dir_template", ""),
            ("dir_template", "."),
            ("dir_template", "{build_number[0]}"),
            ("manifest_glob", ""),
            ("manifest_glob", 5),
            ("manifest_glob", "."),
            ("tools", ["x"]),
        ]
    ],
)
def test_bad_log_rules_are_refused(world, capsys, text):
    (world.dir / "rules.json").write_text(text)
    assert world.land(*world.flags()) == 2
    assert "rules.json" in capsys.readouterr().err
    assert world.connections == [] and not world.store.exists()


@pytest.mark.skipif(sys.version_info >= (3, 13), reason="a valid pattern since 3.13")
def test_a_glob_that_pathlib_refuses_is_a_setting_error(world, capsys):
    (world.dir / "rules.json").write_text(json.dumps({**RULES, "manifest_glob": "**.json"}))
    assert world.land(*world.flags()) == 2
    assert "rules.json: glob '**.json'" in capsys.readouterr().err
    assert world.connections == [] and not world.store.exists()


@pytest.mark.parametrize("name", ["corp.crt", "sub/corp.pem"])
def test_a_bad_certificate_is_named_before_any_request(world, capsys, name):
    path = world.dir / "certs" / name
    path.parent.mkdir(parents=True)
    path.write_bytes(b"-----BEGIN PRIVATE KEY-----\n")
    assert world.land(*world.flags(cert_dir=world.dir / "certs"), "--only", "gerrit") == 0
    path.write_bytes(b"not a certificate")
    assert world.land(*world.flags(cert_dir=world.dir / "certs")) == 2
    assert str(path) in capsys.readouterr().err and world.connections == ["gerrit"]


def test_a_password_file_with_a_byte_order_mark(world):
    (world.dir / "password").write_bytes(b"\xef\xbb\xbf" + PASSWORD.encode() + b"\r\n")
    args = landing._parser()[0].parse_args(["land", "--store", "x", *world.flags()])
    assert landing.settings_from(args, NOW).gerrit.password == PASSWORD


@pytest.mark.parametrize(
    "option",
    [
        ["--definition", "10=review"],
        ["--mapped-runs-only"],
        ["--ado-project", "P"],
        ["--extra-field", "Custom.One"],
    ],
)
def test_an_option_no_source_uses_is_refused(world, capsys, option):
    alone = ["--gerrit-url", "https://gerrit.example.test", "--gerrit-auth", "none"]
    assert world.land(*alone, "--since", "3d", *option) == 2
    assert option[0] in capsys.readouterr().err and world.connections == []


def test_a_file_that_is_no_store_is_left_alone(world, capsys):
    world.store.write_text("notes")
    assert world.land(*world.flags()) == 2
    assert world.store.read_text() == "notes" and world.connections == []


def test_write_options_never_replaces_the_store_or_an_input(world, capsys):
    assert world.land(*world.flags()) == 0
    for target in (world.store, world.dir / "ids.txt", world.dir / "password"):
        before = target.read_bytes()
        assert world.land(*world.flags(), "--write-options", str(target), "--overwrite") == 2
        assert target.read_bytes() == before


# ------------------------------------------------------------------------ secrets


def test_the_password_stays_out_of_the_store_and_the_output(world, capsys):
    assert world.land(*world.flags()) == 0
    out, err = capsys.readouterr()
    assert PASSWORD not in world.dump() + out + err
    settings = landing.settings_from(
        landing._parser()[0].parse_args(["land", "--store", "x", *world.flags()]), NOW
    )
    assert settings.gerrit.password == PASSWORD and PASSWORD not in repr(settings)


def test_no_option_takes_a_password(world, capsys):
    with pytest.raises(SystemExit):
        world.land(*world.flags(), "--gerrit-password", PASSWORD)
    with pytest.raises(SystemExit):
        world.land("--options", str(world.options_file(gerrit_password=PASSWORD)))
    assert "land.conf: unknown option" in capsys.readouterr().err
    assert world.connections == [] and not world.store.exists()


# ----------------------------------------------------------------- real transport


class Handler(http.server.BaseHTTPRequestHandler):
    seen: list

    def do_GET(self):
        self.seen.append((self.path, self.headers.get("Authorization")))
        if self.path.startswith("/r/a/"):
            self.send_response(302)
            self.send_header("Location", "/login")
            self.end_headers()
            return
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b')]}\'\n"3.9.1"')

    def log_message(self, *args):
        pass


@pytest.fixture
def server():
    handler = type("Seen", (Handler,), {"seen": []})
    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{httpd.server_port}", handler.seen
    httpd.shutdown()
    httpd.server_close()


def test_basic_auth_is_sent_to_gerrit_but_not_to_a_redirect(server, tmp_path):
    url, seen = server
    for base in (url, url + "/r"):
        settings = landing.Gerrit(base, "", "basic", "robot", "pw", 10)
        with landing.gerrit_transport(settings, tmp_path) as transport:
            transport(gerrit.VERSION_PATH)
    basic = "Basic cm9ib3Q6cHc="
    assert seen == [
        ("/a/config/server/version", basic),
        ("/r/a/config/server/version", basic),
        ("/login", None),
    ]


def test_anonymous_gerrit_sends_no_credentials(server):
    url, seen = server
    settings = landing.Gerrit(url, "", "none", None, None, 10)
    with landing.gerrit_transport(settings, None) as transport:
        assert transport(gerrit.VERSION_PATH).status == 200
    assert seen == [("/config/server/version", None)]


# ----------------------------------------------------------------- without extras


BLOCK = """
import sys
class Block:
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in {"azure", "msrest", "requests", "requests_kerberos",
                                  "certifi", "configargparse"}:
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
sys.meta_path.insert(0, Block())
from workflow_automations.cycle_time.cli import main
sys.exit(main(sys.argv[1:]))
"""


def test_offline_commands_need_no_extra():
    def call(*argv):
        return subprocess.run(
            [sys.executable, "-c", textwrap.dedent(BLOCK), *argv], capture_output=True, text=True
        )

    scenario = Path(__file__).parent / "scenarios" / "01_happy_path.json"
    assert call("spans", str(scenario)).returncode == 0
    listed = call("--help")
    assert listed.returncode == 0 and "land " in listed.stdout
    for command in ("land", "normalize"):
        refused = call(command, "--help")
        assert refused.returncode == 2 and "cycle-time-ingest" in refused.stderr


def test_land_is_reached_through_the_command(tmp_path, capsys):
    assert cli.main(["land", "--store", str(tmp_path / "s.sqlite")]) == 2
    assert "no source has settings" in capsys.readouterr().err
