"""CT-021: one BRQ and its SRS through the real commands of backlog-sync and cycle-time.

The coupling contract (docs/specs/value-stream.md#coupling-contract) tested end to end. Only
ADO, Gerrit and the build share are synthetic: the capture set stands in for ADO, the
cycle-time input file for the normalized layer, and the landing store for the pipelines and
the share. Everything that crosses from one tool to the other is written by a real
``backlog-sync`` command (identity registry, exports, execution view, stage events) and read
by a real ``cycle-time`` command, with real git for the spec tree and the code clone.

The story, in hours after BASE:

- 0 a customer email (the BRQ's origin date); 24 BRQ (Feature 200) created; 48 moved to a
  backlog iteration, 72 into the release iteration; 80 SRS 201 created.
- 84 the first export holds the SRS for review: its title names a codename. 86 the analyst
  has renamed it, so the next export writes it with no decision (the hold is cleared). 87 the
  codename is back, in the description, and the SRS is held again; 88 a person decides
  ``export`` and the export writes it. Its file is committed to the spec tree.
- 90 the spec change 501 is uploaded, 100 approved, 102 merged: that commit makes the SRS
  ready. 300 a later commit drops a section, so readiness is lost (moves nothing).
- 104 decomposition Task 210 created, 106 Active, 120 Closed.
- Tasks 211 and 212: created 118 and 119, Active 130 and 140, their changes 601 and 602
  merged 158 and 178, Closed 160 and 180.
- Bug 220 affects the SRS: opened 185, its fix 603 merged 192, the nightly of 193 to 196
  contains it, Closed 200.
- 230 release branch os-a/6.x cut from trunk, 240 tag os-a/6.0.0. ``as_of`` is 400.

Hand-derived stages (line "6" for L6 and L7): L0 0-24, L1 24-72 (the backlog move does not
count), L2 72-102 (readiness), L3 102-120 (decomposition Closed), L4 120-130 (first
implementation Task Active), L5 130-180 (last implementation Task Closed), L6 180-200 (the
Bug Closed), L7 200-240 (the tag). They add up to 240 hours, origin to tag.

L2 split: drafting 72-84, gate hold 84-86 (observed, so approximate; cleared), drafting
86-87 (round 2: author time after a hold), gate hold 87-88, drafting 88-90 (round 3), review
wait 90-100, submit wait 100-102. With the SRS restricted the gate does not review it, so
72-90 is all drafting in round 1.
"""

from __future__ import annotations

import contextlib
import csv
import hashlib
import io
import json
import os
import shutil
import socket
import subprocess
import time
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
import yaml

from workflow_automations.ado_common.snapshot import RawSnapshot, save_snapshot
from workflow_automations.backlog_sync import events as bs_events
from workflow_automations.backlog_sync.cli import main as backlog_sync
from workflow_automations.cycle_time import containment, execution_view, srs
from workflow_automations.cycle_time import events as ct_events
from workflow_automations.cycle_time import model as ct_model
from workflow_automations.cycle_time.cli import main as cycle_time
from workflow_automations.cycle_time.ingest import logs, pipelines
from workflow_automations.cycle_time.store import LandingStore

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="needs git")

BASE = datetime(2026, 11, 2, tzinfo=UTC)
H = 3600
AS_OF = 400
COLLECTION = "https://ado.example/Coll"
PARENT = "System.LinkTypes.Hierarchy-Reverse"
CHILD = "System.LinkTypes.Hierarchy-Forward"
AFFECTS = "Microsoft.VSTS.Common.Affects-Forward"
AFFECTED_BY = "Microsoft.VSTS.Common.Affects-Reverse"
RELEASES = "Platform\\Releases"
TEAM = "Team Ports"
NIGHTLY_DEFINITION = "12"

# The SRS's own words. CT may show none of them for a restricted SRS, nor the BRQ's title
# (ever), nor the assignee the execution view carries.
HELD_TITLE = "Port queue limit for Bluebird"  # until 86
SRS_TITLE = "Port queue limit"
SRS_NUMBER = "SRS-IPC-0412"
SRS_TEXT = "A port queue holds at most PORT_MAX_MSGS messages."
BRQ_TITLE = "Message queues"
ASSIGNEE = "Dev One"
CODENAME_TEXT = "Bluebird boards first."  # added to the description at 87
SECRET = (SRS_TITLE, "Bluebird", "PORT_MAX_MSGS", "E_PORT_FULL")
# Never in any cycle-time output, whatever the tier: spec numbers, the BRQ title, the
# assignee. ``INPUT_NEVER`` holds what not even the input file gets.
INPUT_NEVER = (BRQ_TITLE, ASSIGNEE, SRS_NUMBER, "FEAT-IPC-PORTS", "PORT_MAX_MSGS", "E_PORT_FULL")
# Task and Bug titles quote the SRS, as they often do in ADO.
TITLES = {
    210: "[Decomposition] Port queue limit",
    211: "Port queue limit: kernel side",
    212: "Bluebird queue tests",  # the gate's codename rule matches: never shown
    220: "Port queue limit off by one",
}
NEVER = (BRQ_TITLE, ASSIGNEE, SRS_NUMBER, "FEAT-IPC-PORTS", TITLES[212])

GATE_POLICY = r"""
version: 1
scope:
  areas: ['Platform\IPC']
disclosure:
  defaults:
    - {area: 'Platform\IPC', tier: open}
scanner:
  review:
    - {id: codename, pattern: '\bbluebird\b', ignore_case: true}
"""
EXECUTION_POLICY = "fields:\n  product: Custom.Product\n"

READY_BODY = f"""\
<!-- field: Description -->
## Scope
Kernel IPC ports, all products that include `kernel.ipc.ports`.

## Preconditions
A port exists and the sender holds a send right.

## Behaviour
{SRS_TEXT}

## Failure cases
A send to a full port fails with `E_PORT_FULL`.

<!-- field: AcceptanceCriteria -->
- AC-1: A send to a full port fails with `E_PORT_FULL` without blocking the sender.

## Verification
- Test case run on every build.
"""
FAILURES = "## Failure cases\nA send to a full port fails with `E_PORT_FULL`.\n\n"


def t(hours: float) -> str:
    return (BASE + timedelta(hours=hours)).strftime("%Y-%m-%dT%H:%M:%SZ")


def git_env(hours: float) -> dict[str, str]:
    stamp = (BASE + timedelta(hours=hours)).isoformat()
    return {
        **os.environ,
        "GIT_AUTHOR_NAME": "a",
        "GIT_AUTHOR_EMAIL": "a@example.invalid",
        "GIT_COMMITTER_NAME": "a",
        "GIT_COMMITTER_EMAIL": "a@example.invalid",
        "GIT_AUTHOR_DATE": stamp,
        "GIT_COMMITTER_DATE": stamp,
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
    }


class Repo:
    """A local git repository whose every command runs at a chosen hour."""

    def __init__(self, path: Path) -> None:
        self.path = path
        path.mkdir(parents=True)
        self.git(0, "init", "-q", "-b", "master")

    def git(self, hours: float, *args: str) -> str:
        done = subprocess.run(
            ["git", "-C", str(self.path), *args],
            capture_output=True,
            text=True,
            env=git_env(hours),
            check=True,
        )
        return done.stdout.strip()

    def commit(self, hours: float, message: str) -> str:
        self.git(hours, "add", "-A")
        self.git(hours, "commit", "-q", "--allow-empty", "-m", message)
        return self.git(hours, "rev-parse", "HEAD")


# --- ADO, as a capture set --------------------------------------------------------------


def rel(name: str, target: int) -> dict:
    return {"rel": name, "url": f"{COLLECTION}/_apis/wit/workItems/{target}"}


def wi(ado_id: int, kind: str, title: str, rels=(), **fields) -> dict:
    values = {
        "System.Id": ado_id,
        "System.WorkItemType": kind,
        "System.Rev": 1,
        "System.Title": title,
        "System.AreaPath": "Platform\\IPC",
        "System.TeamProject": "Platform",
        "System.State": "Closed",
        **fields,
    }
    return {"id": ado_id, "fields": values, "relations": list(rels)}


# The SRS in ADO at each export: hour -> (revision, title, description).
SRS_VERSIONS = {
    84: (1, HELD_TITLE, SRS_TEXT),
    86: (2, SRS_TITLE, SRS_TEXT),
    87: (3, SRS_TITLE, f"{SRS_TEXT} {CODENAME_TEXT}"),
}


def capture_set(folder: Path, restricted: bool, hour: int) -> Path:
    rev, title, text = SRS_VERSIONS[hour]
    srs_fields = {
        "Custom.SpecNumber": SRS_NUMBER,
        "System.Description": f"<p>{text}</p>",
        "System.Rev": rev,
    }
    if restricted:
        srs_fields["Custom.Disclosure"] = "Restricted"
    children = [rel(CHILD, n) for n in (210, 211, 212)]
    spec = [
        wi(200, "Feature", BRQ_TITLE, [rel(CHILD, 201)], **{"Custom.SpecNumber": "FEAT-IPC-PORTS"}),
        wi(201, "Requirement", title, [rel(PARENT, 200), *children, rel(AFFECTED_BY, 220)],
           **{**srs_fields, "System.State": "Active"}),
    ]  # fmt: skip
    execution = [
        wi(210, "Task", TITLES[210], [rel(PARENT, 201)]),
        wi(211, "Task", TITLES[211], [rel(PARENT, 201)],
           **{"System.AssignedTo": {"displayName": ASSIGNEE, "uniqueName": "dev1@example"}}),
        wi(212, "Task", TITLES[212], [rel(PARENT, 201)]),
        wi(220, "Bug", TITLES[220], [rel(AFFECTS, 201)]),
    ]  # fmt: skip
    folder.mkdir(parents=True)
    entries = []
    for cid, role, roots, items in (
        ("srs", "spec", [201], spec),
        ("work", "execution", [210, 211, 212, 220], execution),
    ):
        snapshot = RawSnapshot(
            producer="test",
            source={"base_url": COLLECTION, "project": "Platform", "query_id": f"q-{cid}"},
            roots=roots,
            items=items,
            linked={},
            captured_at=t(hour),
        )
        path = folder / f"{cid}.json"
        save_snapshot(snapshot, path, overwrite=True)
        entries.append(
            {
                "id": cid,
                "role": role,
                "query_id": f"q-{cid}",
                "file": path.name,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "captured_at": t(hour),
            }
        )
    manifest = {
        "collection": COLLECTION,
        "project": "Platform",
        "number_field": "Custom.SpecNumber",
        "captures": entries,
    }
    path = folder / "capture.yaml"
    path.write_text(yaml.safe_dump(manifest, sort_keys=False), encoding="utf-8")
    return path


# --- the build share and the pipelines, landed ------------------------------------------


class _Page:
    def __init__(self, value: list) -> None:
        self.value = value
        self.continuation_token = None


class _Model:
    def __init__(self, data: dict) -> None:
        self.data = data

    def serialize(self, keep_readonly: bool = False) -> dict:
        return dict(self.data)


class _Builds:
    """The one call ``pipelines.land_runs`` makes to the ADO build client."""

    def __init__(self, runs: list[dict]) -> None:
        self.runs = runs

    def get_builds(self, project: str, **kwargs) -> _Page:
        return _Page([_Model(r) for r in self.runs])


def land_nightly(store_path: Path, share: Path, pinned: str) -> None:
    """Nightly 9001, queued 193 and finished 196, whose manifest pins ``pinned``."""
    run = {
        "id": 9001,
        "buildNumber": "6.0.0.9001",
        "definition": {"id": int(NIGHTLY_DEFINITION), "name": "nightly"},
        "status": "completed",
        "result": "succeeded",
        "queueTime": t(193),
        "startTime": t(193.25),
        "finishTime": t(196),
        "templateParameters": {},
    }
    manifest = share / "nightly" / "6.0.0.9001" / "manifest.json"
    manifest.parent.mkdir(parents=True)
    manifest.write_text(json.dumps({"repos": {"platform/os": pinned}}), encoding="utf-8")
    rules = logs.LogRules.from_mapping(
        {
            "zone": "UTC",
            "dir_template": "{definition}/{build_number}",
            "manifest_glob": "manifest*",
            "tools": [
                {"name": "build", "glob": "build*.log", "start": "(?P<ts>x)", "finish": "(?P<ts>y)"}
            ],
        }
    )
    ticks = iter(range(1000))
    clock = lambda: BASE + timedelta(hours=197, seconds=next(ticks))  # noqa: E731
    definitions = pipelines.DefinitionMap.from_mapping({NIGHTLY_DEFINITION: "nightly"})
    with LandingStore.create(store_path, clock=clock) as store:
        pipelines.land_runs(store, _Builds([run]), "Platform", min_time=BASE)
        found, _ = pipelines.read_runs(store, definitions)
        logs.land_logs(store, share, rules, found)


# --- the cycle-time input: the normalized layer, by hand --------------------------------


def states(*pairs: tuple[str, float]) -> list[dict]:
    return [{"rev": i + 1, "state": s, "at": t(at)} for i, (s, at) in enumerate(pairs)]


def task(ado_id: int, *pairs: tuple[str, float]) -> dict:
    return {
        "id": ado_id,
        "type": "Bug" if ado_id == 220 else "Task",
        "team": TEAM,
        "title": TITLES[ado_id],
        "states": states(*pairs),
        "history": {"created_at": t(pairs[0][1])},
    }


def change(number: int, repo: str, upload: float, approve: float, merge: float, commit: str):
    return {
        "number": number,
        "repo": repo,
        "branch": "master",
        "events": [
            {"kind": "patchset", "at": t(upload), "patchset": 1},
            {"kind": "vote", "at": t(approve), "patchset": 1, "value": 2, "reviewer": "r1"},
            {"kind": "merged", "at": t(merge), "patchset": 1, "commit": commit},
        ],
    }


def cycle_time_input(spec_commit: str, code: dict[int, str]) -> dict:
    def code_topic(wi_id: int, number: int, upload: float, approve: float, merge: float):
        return {
            "id": f"topic-{number}",
            "name": f"wi-{wi_id}",
            "wi_ids": [wi_id],
            "changes": [change(number, "platform/os", upload, approve, merge, code[number])],
        }

    return {
        "schema": ct_model.SCHEMA,
        "version": 1,
        "as_of": t(AS_OF),
        "work_items": [
            task(210, ("Proposed", 104), ("Active", 106), ("Closed", 120)),
            task(211, ("Proposed", 118), ("Active", 130), ("Resolved", 158), ("Closed", 160)),
            task(212, ("Proposed", 119), ("Active", 140), ("Resolved", 178), ("Closed", 180)),
            task(220, ("Proposed", 185), ("Active", 186), ("Resolved", 192), ("Closed", 200)),
        ],
        "spec_items": [
            {
                "id": 200,
                "type": "Feature",
                "origin_at": t(0),
                "origin_kind": "email",
                "history": {
                    "created_at": t(24),
                    "changes": [
                        {"rev": 2, "at": t(48), "field": "iteration", "value": "Platform\\Backlog"},
                        {"rev": 3, "at": t(72), "field": "iteration", "value": RELEASES + "\\6.0"},
                    ],
                },
            },
            {"id": 201, "type": "Requirement", "history": {"created_at": t(80)}},
        ],
        "topics": [
            {
                "id": "topic-501",
                "name": "spec-501",
                "wi_ids": [],
                "role": "spec",
                "srs": [{"id": 201}],
                "changes": [change(501, "platform/system-model", 90, 100, 102, spec_commit)],
            },
            code_topic(211, 601, 132, 148, 158),
            code_topic(212, 602, 142, 168, 178),
            code_topic(220, 603, 188, 190, 192),
        ],
    }


# --- the whole run ----------------------------------------------------------------------


def call(tool, *argv: str) -> tuple[int, str, str]:
    """Run a command line in process: exit code, stdout, stderr."""
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        code = tool(list(argv))
    return code, out.getvalue(), err.getvalue()


@dataclass
class World:
    root: Path
    restricted: bool
    srs_uid: str = ""
    view: Path = field(default_factory=Path)
    events: Path = field(default_factory=Path)
    contained: Path = field(default_factory=Path)
    config: Path = field(default_factory=Path)
    table: Path = field(default_factory=Path)
    outputs: dict[str, str] = field(default_factory=dict)  # name -> text
    log: list[tuple[str, int, str]] = field(default_factory=list)  # (command, exit, stderr)

    def run(self, tool, name: str, *argv: str) -> int:
        code, out, err = call(tool, *argv)
        self.log.append((f"{name} {argv[0]}", code, err))
        if name == "cycle-time":
            self.outputs[f"{argv[0]} stderr"] = err
            self.outputs[f"{argv[0]} stdout"] = out
        return code

    def bs(self, *argv: str) -> None:
        code = self.run(backlog_sync, "backlog-sync", *argv)
        assert code == 0, self.log[-1]

    def ct(self, *argv: str) -> None:
        code = self.run(cycle_time, "cycle-time", *argv)
        assert code == 0, self.log[-1]

    def srs_argv(self, out: Path, *, view=None, events=None, table=None) -> list[str]:
        return [
            "srs", str(self.contained), "--view", str(view or self.view),
            "--events", str(events or self.events), "--config", str(self.config),
            "--containment", str(table or self.table), "-o", str(out),
            "--summary", str(out.with_suffix(".summary.csv")),
            "--specify", str(out.with_suffix(".specify.csv")),
        ]  # fmt: skip


def build(root: Path, restricted: bool) -> World:
    world = World(root, restricted)
    private = root / "backlog-sync-private"  # outside every tree, as BS requires
    private.mkdir(parents=True)
    (private / "policy.yaml").write_text(GATE_POLICY, encoding="utf-8")
    (private / "execution.yaml").write_text(EXECUTION_POLICY, encoding="utf-8")
    registry = str(private / "identity.tsv")
    world.events = private / "events.jsonl"
    events = ["events", "--out", str(world.events)]
    policy = ["--policy", str(private / "policy.yaml")]

    def export(hour: int, *extra: str) -> Path:
        """Export the ADO state of ``hour`` and record the gate's holds as seen then."""
        capture = capture_set(root / f"captures-{hour}", restricted, min(hour, 87))
        out = private / f"export-{hour}"
        world.bs("export", "--capture", str(capture), "--registry", registry, "--out",
                 str(out), *policy, *extra)  # fmt: skip
        world.bs(*events, "--queue", str(out / "review-queue.tsv"), *extra, "--at", t(hour))
        return out

    export(84)  # binds identities; holds the SRS for review
    export(86)  # renamed: nothing to review, nobody decided, the hold is cleared
    held = export(87)  # the codename is back in the description: held again
    # 88: a person decides `export` for every held item, bound to its digests.
    header, *rows = (held / "review-queue.tsv").read_text(encoding="utf-8").splitlines()
    names = header.split("\t")
    decisions = ["uid\tdecision\tfields_sha256\tinputs_sha256\tpolicy_version"]
    for line in rows:
        row = dict(zip(names, line.split("\t"), strict=True))
        decisions.append("\t".join((row["uid"], "export", row["fields_sha256"],
                                    row["inputs_sha256"], row["policy_version"])))  # fmt: skip
    (private / "decisions.tsv").write_text("\n".join(decisions) + "\n", encoding="utf-8")
    second = export(88, "--decisions", str(private / "decisions.tsv"))
    capture = root / "captures-88" / "capture.yaml"
    gate88 = ["--queue", str(second / "review-queue.tsv"),
              "--decisions", str(private / "decisions.tsv")]  # fmt: skip

    # The spec trees in git: the export at 88, the author's ready text at 102 (the merge of
    # spec change 501), a section dropped at 300.
    spec_repo = Repo(root / "system-model")
    for tree in ("open", "restricted"):
        source = second / tree
        if source.is_dir():
            shutil.copytree(source, spec_repo.path / tree)
        (spec_repo.path / tree).mkdir(exist_ok=True)
    spec_repo.commit(88, "export at 88")
    [srs_file] = [
        p
        for p in spec_repo.path.rglob(f"{SRS_NUMBER}.md")
        if "stubs" not in p.parts and "elements" not in p.parts
    ]
    assert srs_file.parts[len(spec_repo.path.parts)] == ("restricted" if restricted else "open")
    front = srs_file.read_text(encoding="utf-8").split("---\n")[1]
    srs_file.write_text(f"---\n{front}---\n{READY_BODY}", encoding="utf-8")
    spec_commit = spec_repo.commit(102, "spec change 501")
    srs_file.write_text(f"---\n{front}---\n{READY_BODY.replace(FAILURES, '')}", encoding="utf-8")
    spec_repo.commit(300, "drop failure cases")
    trees = ["--open", str(spec_repo.path / "open"),
             "--restricted", str(spec_repo.path / "restricted")]  # fmt: skip
    world.bs(*events, *trees, *gate88, "--at", t(AS_OF))  # the gate part adds nothing

    world.view = private / "execution"
    world.bs("execution", "--capture", str(capture), "--registry", registry,
             "--policy", str(private / "execution.yaml"), *("--gate-policy",
             str(private / "policy.yaml")), "--out", str(world.view))  # fmt: skip
    [srs_row] = [r for r in read_tsv(world.view / "spec_items.tsv") if r["ado_id"] == "201"]
    world.srs_uid = srs_row["uid"]

    # The code: trunk, a line 5 that predates the work, and line 6 cut after the Bug fix.
    clones = root / "clones"
    code_repo = Repo(clones / "platform" / "os")
    code_repo.commit(-200, "base")
    code_repo.git(-190, "branch", "os-a/5.x")
    code: dict[int, str] = {}
    for number, merged in ((601, 158), (602, 178), (603, 192)):
        (code_repo.path / f"{number}.c").write_text(f"change {number}\n", encoding="utf-8")
        code[number] = code_repo.commit(merged, f"change {number}")
    code_repo.git(230, "checkout", "-q", "-b", "os-a/6.x")
    code_repo.commit(239, "version 6.0")
    code_repo.git(240, "tag", "-a", "-m", "6.0.0", "os-a/6.0.0")
    code_repo.git(-150, "checkout", "-q", "os-a/5.x")
    code_repo.commit(-150, "version 5.0")
    code_repo.git(-150, "tag", "-a", "-m", "5.0.0", "os-a/5.0.0")
    code_repo.git(250, "checkout", "-q", "master")

    store = root / "landing.sqlite"
    land_nightly(store, root / "share", code[603])

    ct_dir = root / "cycle-time"
    ct_dir.mkdir()
    raw = ct_dir / "input.json"
    raw.write_text(json.dumps(cycle_time_input(spec_commit, code)), encoding="utf-8")
    world.config = ct_dir / "srs-config.json"
    config = {"schema": srs.CONFIG_SCHEMA, "version": 1, "release_iteration_roots": [RELEASES]}
    world.config.write_text(json.dumps(config), encoding="utf-8")
    contain_config = ct_dir / "containment.json"
    contain_config.write_text(
        json.dumps(
            {
                "schema": containment.CONFIG_SCHEMA,
                "version": 1,
                "definitions": {NIGHTLY_DEFINITION: "nightly"},
                "clones": str(clones),
                "repos": {"platform/system-model": str(spec_repo.path)},
                "trunk": "master",
                "lines": [
                    {"name": "5", "branch": "os-a/5.x", "tags": ["os-a/5.*"]},
                    {"name": "6", "branch": "os-a/6.x", "tags": ["os-a/6.*"]},
                ],
            }
        ),
        encoding="utf-8",
    )
    world.contained = ct_dir / "contained.json"
    world.table = ct_dir / "containment.tsv"
    world.ct("contain", str(raw), "--store", str(store), "--config", str(contain_config),
             "--table", str(world.table), "-o", str(world.contained))  # fmt: skip
    stages = ct_dir / "stages.csv"
    world.ct(*world.srs_argv(stages))
    view = ["--view", str(world.view)]
    world.ct("spans", str(world.contained), *view, "-o", str(ct_dir / "spans.csv"))
    world.ct("trace", str(world.contained), *view, "-o", str(ct_dir / "trace.json"))
    world.ct("report", str(world.contained), *view, "-o", str(ct_dir / "report.md"))
    for path in (world.table, stages, stages.with_suffix(".summary.csv"),
                 stages.with_suffix(".specify.csv"), ct_dir / "spans.csv",
                 ct_dir / "trace.json", ct_dir / "report.md"):  # fmt: skip
        world.outputs[path.name] = path.read_text(encoding="utf-8")
    return world


def read_tsv(path: Path) -> list[dict[str, str]]:
    header, *rows = path.read_text(encoding="utf-8").splitlines()
    names = header.split("\t")
    return [dict(zip(names, row.split("\t"), strict=True)) for row in rows]


def read_csv(text: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(text)))


def _offline(*args, **kwargs):
    raise AssertionError("the end-to-end run must not open a network connection")


@pytest.fixture(autouse=True)
def offline(monkeypatch) -> None:
    """Every test, reruns included, runs with socket connections refused."""
    monkeypatch.setattr(socket.socket, "connect", _offline)
    monkeypatch.setattr(socket.socket, "connect_ex", _offline)


@pytest.fixture(scope="module")
def worlds(tmp_path_factory) -> dict[str, World]:
    """Both runs, built once with every socket connection refused; under a minute."""
    started = time.monotonic()
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(socket.socket, "connect", _offline)
        patch.setattr(socket.socket, "connect_ex", _offline)
        built = {
            name: build(tmp_path_factory.mktemp(name), restricted=name == "restricted")
            for name in ("open", "restricted")
        }
    built["open"].outputs["elapsed"] = str(time.monotonic() - started)
    return built


# --- stages -----------------------------------------------------------------------------

EXPECTED = [
    # (line, stage, status, start, end, flags), times in hours after BASE
    ("", "L0", "done", 0, 24, "brq_shared"),
    ("", "L1", "done", 24, 72, "brq_shared"),
    ("", "L2", "done", 72, 102, "readiness_lost"),
    ("", "L3", "done", 102, 120, ""),
    ("", "L4", "done", 120, 130, ""),
    ("", "L5", "done", 130, 180, ""),
    ("6", "L6", "done", 180, 200, ""),
    ("6", "L7", "done", 200, 240, ""),
]


def stage_rows(text: str) -> list[tuple]:
    return [
        (r["line"], r["stage"], r["status"], r["start_utc"], r["end_utc"], r["flags"])
        for r in read_csv(text)
    ]


def expected_rows() -> list[tuple]:
    return [(line, s, st, t(a), t(b), f) for line, s, st, a, b, f in EXPECTED]


@pytest.mark.parametrize("name", ["open", "restricted"])
def test_stages_l0_to_l7_match_the_hand_derived_values_and_add_up(worlds, name) -> None:
    world = worlds[name]
    rows = read_csv(world.outputs["stages.csv"])
    assert stage_rows(world.outputs["stages.csv"]) == expected_rows()
    for row in rows:
        assert (row["srs_id"], row["srs_uid"], row["brq_id"]) == ("201", world.srs_uid, "200")
        assert (row["team"], row["critical_task"]) == (TEAM, "212")
    durations = [int(r["duration_s"]) for r in rows]
    assert durations == [(b - a) * H for *_, a, b, _ in EXPECTED]
    assert sum(durations) == 240 * H  # origin (0) to the release tag (240)
    # Contiguous: each stage starts where the one before it ended.
    assert all(a["end_utc"] == b["start_utc"] for a, b in zip(rows, rows[1:], strict=False))


EXPECTED_SPLIT = {
    # (kind, round, start, end, flags)
    "open": [
        ("drafting", "1", 72, 84, ""),
        ("gate_hold", "1", 84, 86, "approximate;cleared"),
        ("drafting", "2", 86, 87, ""),
        ("gate_hold", "2", 87, 88, "approximate"),
        ("drafting", "3", 88, 90, ""),
        ("review_wait", "3", 90, 100, ""),
        ("submit_wait", "3", 100, 102, ""),
    ],
    # The gate reviews only open items, so nothing held the restricted SRS.
    "restricted": [
        ("drafting", "1", 72, 90, ""),
        ("review_wait", "1", 90, 100, ""),
        ("submit_wait", "1", 100, 102, ""),
    ],
}


def split_rows(text: str) -> list[tuple]:
    return [
        (r["kind"], r["round"], r["start_utc"], r["end_utc"], r["flags"]) for r in read_csv(text)
    ]


def expected_split(name: str) -> list[tuple]:
    return [(k, n, t(a), t(b), f) for k, n, a, b, f in EXPECTED_SPLIT[name]]


@pytest.mark.parametrize("name", ["open", "restricted"])
def test_l2_split_into_drafting_gate_holds_and_review(worlds, name) -> None:
    assert split_rows(worlds[name].outputs["stages.specify.csv"]) == expected_split(name)


def test_stage_events_and_containment_are_what_the_stages_were_cut_from(worlds) -> None:
    world = worlds["open"]
    lines = world.events.read_text(encoding="utf-8").splitlines()
    assert json.loads(lines[0]) == {"schema": ct_events.SCHEMA, "version": ct_events.VERSION}
    got = [(e["uid"], e["kind"], e["at"], e["at_source"]) for e in map(json.loads, lines[1:])]
    uid = world.srs_uid
    assert got == [
        (uid, "gate_queued", t(84), "observed"),
        (uid, "gate_cleared", t(86), "observed"),
        (uid, "gate_queued", t(87), "observed"),
        (uid, "gate_decided", t(88), "observed"),
        (uid, "readiness_passed", t(102), "commit"),
        (uid, "readiness_lost", t(300), "commit"),
    ]
    # Both sides name the same file format and kinds.
    assert (bs_events.SCHEMA, bs_events.VERSION) == (ct_events.SCHEMA, ct_events.VERSION)
    assert {*bs_events.READINESS_KINDS, *bs_events.GATE_KINDS} == set(ct_events.KINDS)
    text = world.events.read_text(encoding="utf-8").casefold()
    assert not [w for w in SECRET + NEVER if w.casefold() in text]  # no titles, text or names
    table = {r["change"]: r for r in read_tsv(world.table)}
    for number in ("601", "602", "603"):  # trunk changes ship with the first major: line 6
        assert (table[number]["line"], table[number]["status"]) == ("6", "tagged")
        assert (table[number]["tag"], table[number]["tag_at"]) == ("os-a/6.0.0", t(240))
    assert table["501"]["status"] == "untagged"  # the spec change, in the spec repo's clone
    nightly = json.loads(world.contained.read_text(encoding="utf-8"))["nightlies"]
    # The nightly builds the code, not the spec repo: the spec change is unknown to it.
    assert nightly == [
        {"id": 9001, "finished_at": t(196), "result": "pass", "changes": [601, 602, 603],
         "unknown": [501]}
    ]  # fmt: skip
    # The Bug's close lag waits on that nightly, then on its verification.
    bug = [r for r in read_csv(world.outputs["spans.csv"]) if r["wi_id"] == "220"]
    assert [(r["kind"], r["start_utc"], r["end_utc"]) for r in bug][-2:] == [
        ("nightly_wait", t(192), t(196)),
        ("verify_wait", t(196), t(200)),
    ]


def test_restricted_srs_changes_no_time_only_the_gate(worlds) -> None:
    def without_uid(world: World) -> list[dict]:
        return [{**r, "srs_uid": ""} for r in read_csv(world.outputs["stages.csv"])]

    assert without_uid(worlds["open"]) == without_uid(worlds["restricted"])
    tiers = {r["ado_id"]: r["tier"] for r in read_tsv(worlds["restricted"].view / "view.tsv")}
    assert tiers == {"210": "restricted", "211": "restricted", "212": "", "220": "restricted"}
    tiers = {r["ado_id"]: r["tier"] for r in read_tsv(worlds["open"].view / "view.tsv")}
    assert tiers == {"210": "open", "211": "open", "212": "", "220": "open"}


# --- disclosure ---------------------------------------------------------------------------


def test_restricted_srs_leaves_its_title_and_text_in_no_cycle_time_output(worlds) -> None:
    """Every report, table, trace and message cycle-time writes or prints, both runs.

    The file ``contain -o`` writes is the input file with its nightlies filled in, so it
    holds the input's Task titles as the input does; it is checked for what the input
    never holds.
    """
    for name, world in worlds.items():
        assert world.log and all(code == 0 for _, code, _ in world.log)
        for output, text in world.outputs.items():
            if output == "elapsed":
                continue
            for word in NEVER + (SECRET if name == "restricted" else ()):
                assert word.casefold() not in text.casefold(), (name, output, word)
        contained = world.contained.read_text(encoding="utf-8").casefold()
        assert not [w for w in INPUT_NEVER if w.casefold() in contained], name


def test_open_run_shows_open_titles_so_the_check_above_can_see_a_leak(worlds) -> None:
    trace = worlds["open"].outputs["trace.json"]
    for wi_id in (210, 211, 220):
        assert f"WI {wi_id}: {TITLES[wi_id]}" in trace
    # An open tier alone does not clear a title: the gate's rule matched Task 212's.
    assert "WI 212:" not in trace and TITLES[212] not in trace
    assert SRS_TITLE in trace  # SECRET would catch it in the restricted run
    restricted = worlds["restricted"].outputs["trace.json"]
    assert all(f"WI {wi_id}: " not in restricted for wi_id in TITLES)


def test_summary_withholds_every_cell_of_one_srs(worlds) -> None:
    rows = read_csv(worlds["open"].outputs["stages.summary.csv"])
    assert rows and {r["team"] for r in rows} == {TEAM}
    assert {r["withheld"] for r in rows} == {"yes"}
    assert all(r["count"] == r["p50_h"] == r["p95_h"] == "" for r in rows)


def test_runs_offline_in_under_a_minute(worlds) -> None:
    assert float(worlds["open"].outputs["elapsed"]) < 60


# --- the contract breaks loudly -----------------------------------------------------------


def _rerun(world: World, tmp_path: Path, **inputs: Path) -> tuple[int, str, str, str]:
    """Run ``cycle-time srs`` again on changed inputs: exit, stages, L2 split, stderr."""
    out = tmp_path / "stages.csv"
    code, _, stderr = call(cycle_time, *world.srs_argv(out, **inputs))
    if code != 0:
        return code, "", "", stderr
    return (
        code,
        out.read_text(encoding="utf-8"),
        out.with_suffix(".specify.csv").read_text(encoding="utf-8"),
        stderr,
    )


def _renamed(path: Path, old: str, target: Path) -> Path:
    header, rest = path.read_text(encoding="utf-8").split("\n", 1)
    cells = header.split("\t")
    assert old in cells
    target.write_text("\t".join(c + "_v2" if c == old else c for c in cells) + "\n" + rest)
    return target


@pytest.mark.parametrize("name", ["view.tsv", "by_srs.tsv", "spec_items.tsv"])
def test_renaming_any_view_column_on_the_backlog_sync_side_fails(worlds, tmp_path, name) -> None:
    world = worlds["open"]
    header = (world.view / name).read_text(encoding="utf-8").split("\n", 1)[0].split("\t")
    assert header
    for column in header:
        copy = tmp_path / column
        shutil.copytree(world.view, copy)
        _renamed(world.view / name, column, copy / name)
        code, _, _, stderr = _rerun(world, tmp_path, view=copy)
        assert code == 2 and f"{name}: unexpected column set" in stderr, column


def test_renaming_any_containment_column_fails(worlds, tmp_path) -> None:
    world = worlds["open"]
    for column in containment.TABLE_COLUMNS:
        table = _renamed(world.table, column, tmp_path / f"{column}.tsv")
        code, _, _, stderr = _rerun(world, tmp_path, table=table)
        assert code == 2 and "columns must be" in stderr, column


@pytest.mark.parametrize(
    ("kind", "flag"),
    [
        ("readiness_passed", "L2 missing"),
        ("readiness_lost", "flag gone"),
        ("gate_queued", "no hold"),
        ("gate_decided", "second hold to L2's end"),
        ("gate_cleared", "first hold merges into the second"),
    ],
)
def test_renaming_an_event_kind_on_the_backlog_sync_side_fails(worlds, tmp_path, kind, flag):
    world = worlds["open"]
    lines = world.events.read_text(encoding="utf-8").splitlines()
    count = sum(json.loads(line).get("kind") == kind for line in lines[1:])
    assert count >= 1
    renamed = [lines[0]]
    for line in lines[1:]:
        event = json.loads(line)
        if event["kind"] == kind:
            event["kind"] += "_v2"
        renamed.append(json.dumps(event))
    events = tmp_path / "events.jsonl"
    events.write_text("\n".join(renamed) + "\n", encoding="utf-8")
    code, stages, split, stderr = _rerun(world, tmp_path, events=events)
    assert code == 0
    assert f"Stage events of kinds this version does not read: {count}\n" in stderr
    assert (stage_rows(stages), split_rows(split)) != (expected_rows(), expected_split("open")), (
        flag
    )


@pytest.mark.parametrize("attribute", ["VIEW_COLUMNS", "BY_SRS_COLUMNS", "SPEC_ITEM_COLUMNS"])
def test_renaming_any_view_column_on_the_cycle_time_side_fails(
    worlds, tmp_path, monkeypatch, attribute
) -> None:
    columns = getattr(execution_view, attribute)
    for old in sorted(columns):
        monkeypatch.setattr(execution_view, attribute, (columns - {old}) | {old + "_v2"})
        code, _, _, stderr = _rerun(worlds["open"], tmp_path)
        assert code == 2 and "unexpected column set" in stderr, old


@pytest.mark.parametrize("kind", ct_events.KINDS)
def test_renaming_an_event_kind_on_the_cycle_time_side_fails(
    worlds, tmp_path, monkeypatch, kind
) -> None:
    def rename(kinds: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(k + "_v2" if k == kind else k for k in kinds)

    for attribute in ("KINDS", "READINESS_KINDS", "GATE_KINDS"):
        monkeypatch.setattr(ct_events, attribute, rename(getattr(ct_events, attribute)))
    world = worlds["open"]
    lines = world.events.read_text(encoding="utf-8").splitlines()[1:]
    count = sum(json.loads(line)["kind"] == kind for line in lines)
    code, stages, split, stderr = _rerun(world, tmp_path)
    assert count >= 1 and code == 0
    assert f"Stage events of kinds this version does not read: {count}\n" in stderr
    assert (stage_rows(stages), split_rows(split)) != (expected_rows(), expected_split("open"))
