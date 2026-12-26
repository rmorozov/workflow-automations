"""CT-016: which merged changes each nightly and each release tag contains, from real git."""

import copy
import dataclasses
import hashlib
import json
import os
import shutil
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from workflow_automations.cycle_time import containment, model
from workflow_automations.cycle_time.cli import main
from workflow_automations.cycle_time.containment import Config, ContainmentError
from workflow_automations.cycle_time.ingest import logs, pipelines
from workflow_automations.cycle_time.spans import compute
from workflow_automations.cycle_time.store import LandingStore, Run

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

T0 = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)
DEFINITIONS = {"12": "nightly", "10": "review"}
RULES = logs.LogRules.from_mapping(
    {
        "zone": "UTC",
        "dir_template": "{definition}/{build_number}",
        "manifest_glob": "manifest*",
        "tools": [
            {"name": "build", "glob": "build*.log", "start": "(?P<ts>x)", "finish": "(?P<ts>y)"}
        ],
    }
)


def iso(moment):
    return moment.isoformat().replace("+00:00", "Z")


class Repo:
    """A local git repository with a deterministic clock."""

    def __init__(self, path: Path):
        self.path = path
        self.clock = T0 - timedelta(days=30)
        path.mkdir(parents=True)
        self.git("init", "-q", "-b", "master")

    def git(self, *args, env=None):
        self.clock += timedelta(minutes=1)
        stamp = self.clock.isoformat()
        full = {
            **os.environ,
            "GIT_AUTHOR_NAME": "a",
            "GIT_AUTHOR_EMAIL": "a@example.invalid",
            "GIT_COMMITTER_NAME": "a",
            "GIT_COMMITTER_EMAIL": "a@example.invalid",
            "GIT_AUTHOR_DATE": stamp,
            "GIT_COMMITTER_DATE": stamp,
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_CONFIG_NOSYSTEM": "1",
            **(env or {}),
        }
        done = subprocess.run(
            ["git", "-C", str(self.path), *args],
            capture_output=True,
            text=True,
            env=full,
            check=True,
        )
        return done.stdout.strip()

    def commit(self, name):
        (self.path / name).write_text(name)
        self.git("add", name)
        self.git("commit", "-q", "-m", name)
        return self.git("rev-parse", "HEAD")


def tree_state(root: Path):
    """Every file and directory with its bytes and mtime, to show git wrote nothing."""
    state = {}
    for path in sorted(root.rglob("*")):
        stat = path.lstat()
        digest = hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else ""
        state[str(path)] = (stat.st_mtime_ns, stat.st_size, digest)
    return state


class Page:
    def __init__(self, value):
        self.value = value
        self.continuation_token = None


class Model:
    def __init__(self, data):
        self.data = data

    def serialize(self, keep_readonly=False):
        return dict(self.data)


class Client:
    def __init__(self, runs):
        self.runs = runs

    def get_builds(self, project, **kwargs):
        return Page([Model(r) for r in self.runs])


def run_json(build_id, hours, result="succeeded", status="completed", definition=12):
    queued = T0 + timedelta(hours=hours)
    data = {
        "id": build_id,
        "buildNumber": f"5.0.0.{build_id}",
        "definition": {"id": definition, "name": "nightly"},
        "status": status,
        "result": result if status == "completed" else None,
        "queueTime": iso(queued),
        "startTime": iso(queued + timedelta(minutes=1)),
        "finishTime": iso(queued + timedelta(hours=1)) if status == "completed" else None,
        "templateParameters": {},
    }
    return data


def change(number, repo, branch, commit, merged=True, hours=0):
    events = [{"at": iso(T0 + timedelta(hours=hours)), "kind": "patchset", "patchset": 1}]
    if merged:
        merge = {"at": iso(T0 + timedelta(hours=hours, minutes=5)), "kind": "merged"}
        if commit:
            merge["commit"] = commit
        events.append(merge)
    else:
        events.append({"at": iso(T0 + timedelta(hours=hours, minutes=5)), "kind": "abandoned"})
    return {"number": number, "repo": repo, "branch": branch, "events": events}


@pytest.fixture(scope="module")
def built(tmp_path_factory):
    """Clones, a landing store with five nightlies, an input and a config, built once."""
    tmp_path = tmp_path_factory.mktemp("containment")
    clones = tmp_path / "clones"
    os_repo = Repo(clones / "platform" / "os")
    base = os_repo.commit("base")
    # An imported annotated tag without a tagger line: it has no creation date of its own.
    legacy = f"object {base}\ntype commit\ntag legacy/1\n\nimported\n"
    tag_object = subprocess.run(
        [
            "git",
            "-C",
            str(os_repo.path),
            "hash-object",
            "-t",
            "tag",
            "-w",
            "--literally",
            "--stdin",
        ],
        input=legacy,
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    os_repo.git("update-ref", "refs/tags/legacy/1", tag_object)
    a = os_repo.commit("A")  # 101 trunk, before nightly 1
    os_repo.git("branch", "os-a/5.x")
    f = os_repo.commit("F")  # 102 trunk fix, after nightly 1
    os_repo.git("checkout", "-q", "-b", "side", f)
    os_repo.commit("S")
    os_repo.git("checkout", "-q", "master")
    os_repo.commit("other")
    os_repo.git("merge", "-q", "--no-ff", "-m", "merge side", "side")
    m = os_repo.git("rev-parse", "HEAD")  # 103 merged as a merge commit
    b = os_repo.commit("B")  # 104 rebased: linear on master
    trunk_nightly_2 = b
    os_repo.git("branch", "os-a/6.x")
    g = os_repo.commit("G")  # 106 after 6.x branched
    os_repo.git("branch", "os-a/7.x")
    h = os_repo.commit("H")  # 107 no tag yet
    # Release line 5: version bump tagged 5.0.0 (annotated), then the cherry-pick of F.
    os_repo.git("checkout", "-q", "os-a/5.x")
    os_repo.commit("version-5.0")
    os_repo.git("tag", "-a", "-m", "5.0.0", "os-a/5.0.0")
    os_repo.git("cherry-pick", "-x", f)
    f5 = os_repo.git("rev-parse", "HEAD")  # 105 on os-a/5.x
    os_repo.git("tag", "os-a/5.1.0")
    line5_nightly = f5
    os_repo.git("checkout", "-q", "os-a/6.x")
    os_repo.commit("version-6.0")
    os_repo.git("tag", "os-a/6.0.0")
    os_repo.git("checkout", "-q", "os-a/7.x")
    os_repo.commit("version-7.0")
    os_repo.git("tag", "os-a/7.0.0")
    os_repo.git("checkout", "-q", "master")
    lib = Repo(clones / "platform" / "lib")
    lib_commit = lib.commit("L")  # 108: the manifest does not name lib

    share = tmp_path / "share"
    manifests = {
        1: {"repos": {"platform/os": a}},
        2: {"repos": [{"name": "platform/os", "revision": trunk_nightly_2}]},
        3: {"repos": {"platform/os": line5_nightly}},
        4: {"repos": {"platform/os": h}},
    }
    for run_id, body in manifests.items():
        target = share / "nightly" / f"5.0.0.{run_id}" / "manifest.json"
        target.parent.mkdir(parents=True)
        target.write_text(json.dumps(body))
    (share / "nightly" / "5.0.0.5").mkdir(parents=True)  # walked, no manifest
    runs = [
        run_json(1, 1),
        run_json(2, 30, result="partiallySucceeded"),
        run_json(3, 31),
        run_json(4, 40, status="inProgress"),
        run_json(5, 41),
        run_json(6, 42, definition=10),  # a review run: not a nightly
    ]
    store_path = tmp_path / "landing.sqlite"
    ticks = iter(range(1_000))
    clock = lambda: T0 + timedelta(days=3, seconds=next(ticks))  # noqa: E731
    with LandingStore.create(store_path, clock=clock) as store:
        pipelines.land_runs(store, Client(runs), "P", min_time=T0 - timedelta(days=1))
        found, _ = pipelines.read_runs(store, pipelines.DefinitionMap.from_mapping(DEFINITIONS))
        logs.land_logs(store, share, RULES, found)

    topics = [
        {"id": "t1", "wi_ids": [1], "changes": [change(101, "platform/os", "master", a)]},
        {
            "id": "t2",
            "wi_ids": [1],
            "changes": [
                change(102, "platform/os", "master", f, hours=2),
                change(103, "platform/os", "master", m, hours=3),
                change(104, "platform/os", "master", b, hours=4),
                change(105, "platform/os", "os-a/5.x", f5, hours=5),
                change(106, "platform/os", "master", g, hours=6),
                change(107, "platform/os", "master", h, hours=7),
                change(108, "platform/lib", "master", lib_commit, hours=8),
                change(109, "platform/os", "master", "dead" * 10, hours=9),
                change(110, "platform/os", "feature/x", a, hours=10),
                change(111, "platform/os", "master", None, merged=False, hours=11),
                change(112, "platform/os", "master", None, hours=12),
                change(113, "platform/none", "master", a, hours=13),
                # On line 6's branch, a commit that line 5's tags also contain: line 6 counts
                # only its own tags.
                change(114, "platform/os", "os-a/6.x", a, hours=14),
            ],
        },
    ]
    raw = {
        "schema": model.SCHEMA,
        "version": 1,
        "as_of": iso(T0 + timedelta(days=5)),
        "work_items": [
            {
                "id": 1,
                "type": "Bug",
                "team": "t",
                "states": [{"rev": 1, "state": "Active", "at": iso(T0)}],
            }
        ],
        "topics": topics,
    }
    config_data = {
        "schema": containment.CONFIG_SCHEMA,
        "version": 1,
        "definitions": DEFINITIONS,
        "clones": str(clones),
        "trunk": "master",
        "lines": [
            {"name": "5", "branch": "os-a/5.x", "tags": ["os-a/5.*"]},
            {"name": "6", "branch": "os-a/6.x", "tags": "os-a/6.*"},
            {"name": "7", "branch": "os-a/7.x", "tags": ["os-a/7.*"]},
        ],
    }
    return {"clones": clones, "store": store_path, "raw": raw, "config_data": config_data}


@pytest.fixture
def world(built, tmp_path):
    """The built world with its own copies of the input and the config."""
    input_path = tmp_path / "input.json"
    input_path.write_text(json.dumps(built["raw"]))
    config_path = tmp_path / "containment.json"
    config_path.write_text(json.dumps(built["config_data"]))
    return {
        **built,
        "tmp": tmp_path,
        "raw": copy.deepcopy(built["raw"]),
        "config_data": copy.deepcopy(built["config_data"]),
        "input": input_path,
        "config": config_path,
    }


def run(world):
    config = Config.load(world["config"])
    with LandingStore.open(world["store"], readonly=True) as store:
        return containment.contain(copy.deepcopy(world["raw"]), store, config)


def test_nightly_containment_by_ancestry(world):
    before = tree_state(world["clones"])
    result = run(world)
    nightlies = {n["id"]: n for n in result.data["nightlies"]}
    assert sorted(nightlies) == [1, 2, 3, 4, 5]  # the review run is not a nightly
    always_unknown = [
        108,
        109,
        112,
        113,
    ]  # lib not in manifest, missing commit, no commit, no clone
    # 1: trunk at A. 101 merged before its hash, 102 after; 110 is A on another branch.
    assert nightlies[1]["changes"] == [101, 110, 114]
    assert nightlies[1]["unknown"] == always_unknown
    # 2: a merge commit (103) and a rebased one (104); 105 is the cherry-pick, not on trunk.
    assert nightlies[2]["changes"] == [101, 102, 103, 104, 110, 114]
    # 3: line 5 has the cherry-pick and what it inherited from trunk, never the trunk fix.
    assert nightlies[3]["changes"] == [101, 105, 110, 114]
    # 4: still running, but its manifest is read.
    assert "finished_at" not in nightlies[4] and "result" not in nightlies[4]
    assert nightlies[4]["changes"] == [101, 102, 103, 104, 106, 107, 110, 114]
    # 5: no manifest landed: every merged change is unknown, none known to be missing.
    assert nightlies[5]["changes"] == []
    assert nightlies[5]["unknown"] == [101, *range(102, 111), 112, 113, 114]
    assert 111 not in nightlies[5]["unknown"]  # abandoned: in no nightly
    assert tree_state(world["clones"]) == before


def test_partially_succeeded_nightly_is_a_fail_with_its_changes(world):
    nightlies = {n["id"]: n for n in run(world).data["nightlies"]}
    assert nightlies[1]["result"] == "pass"
    assert nightlies[1]["finished_at"] == iso(T0 + timedelta(hours=2))
    assert nightlies[2]["result"] == "fail"
    assert 103 in nightlies[2]["changes"]  # so a Bug can be verified on it


def test_release_table(world):
    rows = {int(r["change"]): r for r in run(world).table}
    picked = {n: (r["line"], r["status"], r["tag"], r["reason"]) for n, r in rows.items()}
    assert picked == {
        101: ("5", "tagged", "os-a/5.0.0", ""),
        # The trunk fix ships with 6, the first major whose tag contains it, not 7 again.
        102: ("6", "tagged", "os-a/6.0.0", ""),
        103: ("6", "tagged", "os-a/6.0.0", ""),
        104: ("6", "tagged", "os-a/6.0.0", ""),
        # Its cherry-pick counts on line 5 only, by the first 5.x tag that contains it.
        105: ("5", "tagged", "os-a/5.1.0", ""),
        # Merged after 6.x branched: shipped by the tag of the line branched later.
        106: ("7", "tagged", "os-a/7.0.0", ""),
        107: ("", "untagged", "", ""),
        108: ("", "untagged", "", ""),
        109: ("", "unknown", "", "missing_commit"),
        110: ("", "untracked", "", ""),
        112: ("", "unknown", "", "no_commit"),
        113: ("", "unknown", "", "no_clone"),
        114: ("6", "tagged", "os-a/6.0.0", ""),
    }
    assert 111 not in rows
    # Tag times are UTC; the annotated tag carries its tagger date.
    assert rows[101]["tag_at"].endswith("Z")
    assert rows[101]["tag_at"] < rows[105]["tag_at"]


def test_output_loads_and_feeds_spans(world):
    result = run(world)
    data = model.load(result.data)
    assert {n.id for n in data.nightlies} == {1, 2, 3, 4, 5}
    compute(data)
    assert result.data["topics"] == world["raw"]["topics"]


def test_store_after_as_of_is_ignored(world):
    world["raw"]["as_of"] = iso(T0 - timedelta(days=10))  # before anything was landed
    assert run(world).data["nightlies"] == []


def test_manifest_formats():
    xml = b"""<?xml version="1.0"?>
    <manifest>
      <default revision="refs/heads/master"/>
      <project name="platform/os" revision="ABCDEF1234567"/>
      <project name="platform/lib"/>
    </manifest>"""
    assert containment.parse_manifest(xml, "repo-xml") == {
        "platform/os": "abcdef1234567",
        "platform/lib": None,  # a branch name pins nothing
    }
    two = b'{"repos": [{"name": "a", "hash": "1234567"}, {"name": "a", "hash": "7654321"}]}'
    assert containment.parse_manifest(two, "json") == {"a": None}
    with pytest.raises(ContainmentError, match="no repos"):
        containment.parse_manifest(b"{}", "json")
    with pytest.raises(ContainmentError, match="not XML"):
        containment.parse_manifest(b"<", "repo-xml")


@pytest.mark.parametrize(
    "change, message",
    [
        ({"schema": "x"}, "schema"),
        ({"definitions": {"10": "review"}}, "nightly"),
        ({"manifest_format": "yaml"}, "manifest_format"),
        ({"lines": []}, "lines"),
        ({"lines": [{"name": "5", "branch": "master", "tags": "x"}]}, "trunk branch"),
        ({"lines": [{"name": "5", "branch": "b", "tags": []}]}, "tags"),
        ({"trunk": ""}, "trunk"),
    ],
)
def test_config_is_validated(world, change, message):
    data = {**world["config_data"], **change}
    with pytest.raises(ContainmentError, match=message):
        Config.from_mapping(data, world["tmp"])


def test_clone_paths(world):
    data = {**world["config_data"], "clones": "clones", "repos": {"platform/os": "elsewhere/os"}}
    config = Config.from_mapping(data, world["tmp"])
    assert config.clone_of("platform/os") == world["tmp"] / "clones" / "elsewhere" / "os"
    assert config.clone_of("platform/lib") == world["tmp"] / "clones" / "platform" / "lib"
    assert config.clone_of("../etc") is None
    assert config.clone_of("/abs") is None


def test_cli_writes_input_and_table(world, capsys):
    out = world["tmp"] / "out.json"
    table = world["tmp"] / "containment.tsv"
    original = world["input"].read_bytes()
    args = [
        "contain",
        str(world["input"]),
        "--store",
        str(world["store"]),
        "--config",
        str(world["config"]),
        "-o",
        str(out),
        "--table",
        str(table),
    ]
    assert main(args) == 0
    assert world["input"].read_bytes() == original
    written = json.loads(out.read_text())
    assert [n["id"] for n in written["nightlies"]] == [1, 2, 3, 4, 5]
    lines = table.read_text().splitlines()
    assert lines[0].split("\t") == list(containment.TABLE_COLUMNS)
    assert len(lines) == 14
    err = capsys.readouterr().err
    assert "nightly 5: no manifest" in err
    assert "change 109: merged commit is not in its clone" in err
    # An existing output is refused without --overwrite, and nothing is written.
    table.unlink()
    assert main(args) == 2
    assert not table.exists()
    assert main([*args, "--overwrite"]) == 0
    assert table.exists()


def test_cli_bad_config_exits_2(world, capsys):
    world["config"].write_text("{}")
    args = ["contain", str(world["input"]), "--store", str(world["store"])]
    assert main([*args, "--config", str(world["config"]), "-o", str(world["tmp"] / "o")]) == 2
    assert "schema" in capsys.readouterr().err


def test_walk_agrees_with_pairwise_ancestry(tmp_path):
    repo = Repo(tmp_path / "r")
    root = repo.commit("root")
    one = repo.commit("one")
    two = repo.commit("two")
    repo.git("checkout", "-q", "--orphan", "other")
    stray = repo.commit("stray")  # no common ancestor with the rest
    clone = containment.Clone.open(repo.path)
    linked = frozenset({one, two})
    assert clone.contained(one, linked) == {one: True, two: False}
    assert clone.contained(two, frozenset({root, one, two})) == {root: True, one: True, two: True}
    # Unrelated histories have no common ancestor: each commit is asked on its own.
    mixed = frozenset({one, stray})
    assert clone.contained(two, mixed) == {one: True, stray: False}
    assert clone.contained(stray, mixed) == {one: False, stray: True}
    assert containment.Clone.open(tmp_path / "missing") is None
    # A plain folder inside a repo is not that repo's clone.
    (repo.path / "plain").mkdir()
    assert containment.Clone.open(repo.path / "plain") is None


def test_tags_after_as_of_did_not_exist_yet(world):
    rows = {int(r["change"]): r for r in run(world).table}
    # Cut between the 5.1.0 and 6.0.0 tags: 6 and 7 are not tagged yet.
    world["raw"]["as_of"] = rows[105]["tag_at"]
    later = {int(r["change"]): r for r in run(world).table}
    assert (later[101]["tag"], later[105]["tag"]) == ("os-a/5.0.0", "os-a/5.1.0")
    assert [later[n]["status"] for n in (102, 106, 114)] == ["untagged"] * 3
    assert later[102]["line"] == "" and later[114]["line"] == "6"


def test_tag_without_tagger_uses_its_commit_date(world):
    clone = containment.Clone.open(world["clones"] / "platform" / "os")
    root = clone._git("rev-list", "--max-parents=0", "HEAD").stdout.strip()
    tags = dict(clone.tags_containing(root))
    assert "legacy/1" in tags
    assert not clone.skipped_tags
    assert run(world).table  # an old imported tag does not stop the run


def test_manifests_landed_after_as_of_are_ignored(world):
    with LandingStore.open(world["store"], readonly=True) as store:
        walk = store.runs(logs.SOURCE)[0].started_at
    # After the runs were landed, before the share was walked: no manifest yet.
    world["raw"]["as_of"] = iso(datetime.fromisoformat(walk) - timedelta(microseconds=1))
    result = run(world)
    nightlies = {n["id"]: n for n in result.data["nightlies"]}
    assert sorted(nightlies) == [1, 2, 3, 4, 5]
    assert all(n["changes"] == [] for n in nightlies.values())
    assert "nightly 1: no manifest; its containment is unknown" in result.problems


def test_cli_refuses_the_same_file_twice(world, capsys):
    args = ["contain", str(world["input"]), "--store", str(world["store"])]
    args += ["--config", str(world["config"]), "--overwrite"]
    assert main([*args, "-o", str(world["input"])]) == 2
    assert "three different files" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("glob", "link", "target", "skipped"),
    [
        ("manifest*", None, None, 0),
        ("**/manifest*", None, None, 0),
        ("manifest.json", "manifest.json", "expired", 1),
        ("**/manifest.json", "manifest.json", "expired", 1),
        ("out/manifest*", "out", "expired", 1),
        ("**/manifest*", "out", "elsewhere", 1),
        ("manifest*", "cache", "expired", 0),
    ],
)
def test_a_link_that_may_hide_a_manifest_is_counted(tmp_path, glob, link, target, skipped):
    directory = tmp_path / "share" / "nightly" / "5.0.0.1"
    directory.mkdir(parents=True)
    (directory / "build.log").write_text("")
    (tmp_path / "elsewhere").mkdir()
    (tmp_path / "elsewhere" / "manifest.json").write_text("{}")
    if link:
        (directory / link).symlink_to(tmp_path / target)
    rules = dataclasses.replace(RULES, manifest_glob=glob)
    with LandingStore.create(tmp_path / "s.sqlite") as store:
        pipelines.land_runs(
            store, Client([run_json(1, 1, result="failed")]), "P", min_time=T0 - timedelta(days=1)
        )
        found = pipelines.read_runs(store, pipelines.DefinitionMap.from_mapping(DEFINITIONS))[0]
        summary = logs.land_logs(store, tmp_path / "share", rules, found)
        (walk,) = store.history(logs.SOURCE, logs.DIR_KIND, 1)
    assert walk.meta["manifests_skipped"] == skipped
    assert len(summary.problems) == skipped


def test_only_a_failed_nightly_shown_to_have_no_manifest_built_nothing(tmp_path, monkeypatch):
    share = tmp_path / "share" / "nightly"
    pinned = json.dumps({"repos": {"platform/os": "a" * 40}})
    for run_id in (1, 2, 3, 5, 6, 7, 8, 9, 10, 11, 12, 13):  # 4: its directory is gone
        (share / f"5.0.0.{run_id}").mkdir(parents=True)
    (share / "5.0.0.2" / "manifest.json").write_text("{")
    (share / "5.0.0.3" / "manifest.json").write_text(pinned)
    (tmp_path / "elsewhere.json").write_text(pinned)
    (share / "5.0.0.6" / "manifest.json").symlink_to(tmp_path / "elsewhere.json")
    (share / "5.0.0.10" / "manifest.json").symlink_to(tmp_path / "expired.json")
    (share / "5.0.0.11" / "manifests").mkdir()
    now = T0 + timedelta(hours=10)
    definitions = pipelines.DefinitionMap.from_mapping(DEFINITIONS)

    def land(store, *runs):
        pipelines.land_runs(store, Client(list(runs)), "P", min_time=T0 - timedelta(days=1))
        return pipelines.read_runs(store, definitions)[0]

    walk = logs._walk

    def slow_walk(root, rules, run, summary):
        """The share takes hours to read: run 9 ends after its directory was read.
        Run 12's walk is from before walks said what they looked for."""
        nonlocal now
        result = walk(root, rules, run, summary)
        if run.id == 9:
            now = T0 + timedelta(hours=30)
        return result

    tree = os.walk

    def broken_walk(top, onerror):
        if Path(top).name == "5.0.0.13":
            onerror(PermissionError(13, "Permission denied"))
        return tree(top, onerror=onerror)

    put_json = Run.put_json

    def put_old(self, kind, object_id, value, meta=None, fetched_at=None):
        meta = None if (kind, object_id) == (logs.DIR_KIND, 12) else meta
        return put_json(self, kind, object_id, value, meta=meta, fetched_at=fetched_at)

    monkeypatch.setattr(logs, "_walk", slow_walk)
    monkeypatch.setattr(logs.os, "walk", broken_walk)
    monkeypatch.setattr(Run, "put_json", put_old)
    with LandingStore.create(tmp_path / "s.sqlite", clock=lambda: now) as store:
        failed = [run_json(n, n, result="failed") for n in (6, 1, 2, 3, 4, 10, 11, 12, 13)]
        partial = run_json(7, 7, result="partiallySucceeded")
        running = [run_json(n, 9, status="inProgress") for n in (5, 9)]
        found = land(store, *failed, partial, *running)
        logs.land_logs(store, tmp_path / "share", RULES, [r for r in found if r.id != 9])
        # The share expires the link that the first walk could not follow.
        (share / "5.0.0.10" / "manifest.json").unlink()
        ten = [r for r in found if r.id == 10]
        summary = logs.land_logs(store, tmp_path / "share", RULES, ten)
        assert not summary.problems
        logs.land_logs(store, tmp_path / "share", RULES, [r for r in found if r.id == 9])
        # 5 fails after its walk, 9 between its walk and the landing. 8 is walked by someone
        # who does not know that its definition is a nightly.
        late = [run_json(5, 20, result="failed"), run_json(9, 20, result="failed")]
        found = land(store, *late, run_json(8, 20, result="failed"))
        other = [dataclasses.replace(r, kind="review") for r in found if r.id == 8]
        logs.land_logs(store, tmp_path / "share", RULES, other)
        config = Config.from_mapping(
            {
                "schema": containment.CONFIG_SCHEMA,
                "version": 1,
                "definitions": DEFINITIONS,
                "clones": "clones",
                "trunk": "master",
                "lines": [{"name": "5", "branch": "os-a/5.x", "tags": "os-a/5.*"}],
            },
            tmp_path,
        )
        problems = []
        nightlies = {n.run.id: n for n in containment.read_nightlies(store, config, None, problems)}
        entry = containment._nightly(nightlies[1], [], {}, containment._Clones(config), problems)
    assert sorted(nightlies) == list(range(1, 14))
    assert [n for n, x in nightlies.items() if x.unbuilt] == [1]
    assert nightlies[3].repos == {"platform/os": "a" * 40}
    assert entry["result"] == "fail" and "changes" not in entry and "unknown" not in entry
    assert "nightly 1: failed without a manifest; no Bug is verified on it" in problems
    assert "nightly 4: no manifest; its containment is unknown" in problems
