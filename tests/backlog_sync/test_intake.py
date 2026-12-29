"""`backlog-sync intake` on synthetic captures: BS-024 acceptance."""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
import yaml

from workflow_automations.ado_common.snapshot import RawSnapshot, save_snapshot
from workflow_automations.backlog_sync.capture import load_manifest
from workflow_automations.backlog_sync.cli import main
from workflow_automations.backlog_sync.intake import (
    IntakeError,
    intake_report,
    parse_config,
)

COLLECTION = "https://ado.example/Coll"
GOAL_LINK = "Custom.ServesGoal-Forward"
PARENT = "System.LinkTypes.Hierarchy-Reverse"
RELATED = "System.LinkTypes.Related"
CAPTURED = "2026-12-01T12:00:00+00:00"
RELEASE = "Platform\\Releases\\5.3"

CONFIG = """\
release_iteration_roots: ['Platform\\Releases']
origin:
  date_field: Custom.OriginDate
  kind_field: Custom.OriginKind
  kinds: [customer, market, internal]
goal:
  link_type: Custom.ServesGoal-Forward
  work_item_type: Goal
  no_goal_tag: serves-no-goal
"""

SECRET_TITLE = "Acme Corp escalation from CFO"
SECRET_TEXT = "per email of J. Doe at Acme"


def rel(name: str, target: int) -> dict:
    return {"rel": name, "url": f"{COLLECTION}/_apis/wit/workItems/{target}"}


def feature(ado_id: int, *, goal: int | None = 900, rels=(), **fields) -> dict:
    f = {
        "System.Id": ado_id,
        "System.WorkItemType": "Feature",
        "System.Rev": 1,
        "System.Title": f"{SECRET_TITLE} {ado_id}",
        "System.Description": SECRET_TEXT,
        "System.IterationPath": RELEASE,
        "Custom.SpecNumber": f"BRQ-{ado_id}",
        "Custom.OriginDate": "2026-10-01T00:00:00Z",
        "Custom.OriginKind": "customer",
        "Custom.OriginReference": SECRET_TEXT,
    }
    for key, value in fields.items():
        name = key.replace("__", ".")
        if value is None:
            f.pop(name, None)
        else:
            f[name] = value
    relations = list(rels)
    if goal is not None:
        relations.append(rel(GOAL_LINK, goal))
    return {"id": ado_id, "fields": f, "relations": relations}


def goal_item(ado_id: int, kind: str = "Goal") -> dict:
    fields = {"System.Id": ado_id, "System.WorkItemType": kind, "System.Rev": 1}
    return {"id": ado_id, "fields": fields, "relations": []}


def capture_set(folder: Path, items: list[dict], linked: dict[int, dict] | None = None) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    snap = RawSnapshot(
        producer="test",
        source={"base_url": COLLECTION, "project": "Platform", "query_id": "q-brq"},
        roots=[i["id"] for i in items if i["fields"]["System.WorkItemType"] == "Feature"],
        items=items,
        linked=linked or {},
        captured_at=CAPTURED,
    )
    path = folder / "brq.json"
    save_snapshot(snap, path, overwrite=True)
    doc = {
        "collection": COLLECTION,
        "project": "Platform",
        "number_field": "Custom.SpecNumber",
        "captures": [
            {
                "id": "brq",
                "role": "spec",
                "query_id": "q-brq",
                "file": path.name,
                "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                "captured_at": CAPTURED,
            }
        ],
    }
    manifest = folder / "capture.yaml"
    manifest.write_text(yaml.safe_dump(doc), encoding="utf-8")
    return manifest


def codes(tmp_path: Path, items: list[dict], linked=None) -> dict[int, list[str]]:
    report = intake_report(
        load_manifest(capture_set(tmp_path, items, linked)), parse_config(CONFIG)
    )
    found: dict[int, list[str]] = {}
    for f in report.findings:
        found.setdefault(f.ado_id, []).append(f.code)
    return found


def test_complete_feature_is_quiet(tmp_path: Path) -> None:
    assert codes(tmp_path, [feature(1), goal_item(900)]) == {}


def test_missing_goal_and_explicit_no_goal_are_told_apart(tmp_path: Path) -> None:
    items = [
        feature(1, goal=None),
        feature(2, goal=None, System__Tags="must-must; Serves-No-Goal"),
    ]
    manifest = capture_set(tmp_path, items)
    report = intake_report(load_manifest(manifest), parse_config(CONFIG))
    assert [(f.ado_id, f.code) for f in report.findings] == [(1, "no-goal")]
    assert (report.with_goal, report.no_goal_tagged, report.without_goal) == (0, 1, 1)


def test_goal_and_tag_together_is_reported(tmp_path: Path) -> None:
    items = [feature(1, System__Tags="serves-no-goal"), goal_item(900)]
    assert codes(tmp_path, items) == {1: ["goal-and-no-goal-tag"]}


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        ({"Custom__OriginKind": "rumour"}, ["unknown-origin-kind"]),
        ({"Custom__OriginKind": "  Market "}, []),
        ({"Custom__OriginKind": None}, ["no-origin-kind"]),
        ({"Custom__OriginKind": ""}, ["no-origin-kind"]),
        ({"Custom__OriginDate": "last spring"}, ["bad-origin-date"]),
        ({"Custom__OriginDate": "2026-13-01"}, ["bad-origin-date"]),
        ({"Custom__OriginDate": 20261001}, ["bad-origin-date"]),
        ({"Custom__OriginDate": "2026-12-01T12:00:01Z"}, ["future-origin-date"]),
        ({"Custom__OriginDate": "2026-12-01T12:00:00Z"}, []),
        ({"Custom__OriginDate": "2026-11-30"}, []),
        ({"Custom__OriginDate": None}, ["no-origin-date"]),
        (
            {"Custom__OriginDate": None, "Custom__OriginKind": "x"},
            ["no-origin-date", "unknown-origin-kind"],
        ),
    ],
)
def test_origin_date_and_kind(tmp_path: Path, fields: dict, expected: list[str]) -> None:
    found = codes(tmp_path, [feature(1, **fields), goal_item(900)])
    assert found.get(1, []) == expected


def test_goal_outside_the_captures_still_counts(tmp_path: Path) -> None:
    assert codes(tmp_path, [feature(1, goal=12345)]) == {}


def test_captured_target_of_another_type_is_not_a_goal(tmp_path: Path) -> None:
    items = [feature(1, goal=None, rels=[rel(GOAL_LINK, 50)]), goal_item(50, "Epic")]
    assert codes(tmp_path, items) == {1: ["no-goal"]}
    # Known only as a linked neighbour: its type still decides.
    linked = {60: {"System.WorkItemType": "Goal"}}
    assert codes(tmp_path, [feature(1, goal=60)], linked) == {}
    linked = {60: {"System.WorkItemType": "Requirement"}}
    assert codes(tmp_path, [feature(1, goal=60)], linked) == {1: ["no-goal"]}


def test_other_link_types_do_not_count(tmp_path: Path) -> None:
    items = [feature(1, goal=None, rels=[rel(RELATED, 900)]), goal_item(900)]
    assert codes(tmp_path, items) == {1: ["no-goal"]}


def test_feature_outside_release_iterations_is_skipped(tmp_path: Path) -> None:
    items = [
        feature(1, goal=None, System__IterationPath="Platform\\Backlog"),
        feature(2, goal=None, System__IterationPath="Platform\\Releases"),  # the root itself
        feature(3, goal=None, System__IterationPath=None),
        feature(4, goal=None, System__IterationPath="platform/releases/6.x"),
    ]
    manifest = capture_set(tmp_path, items)
    report = intake_report(load_manifest(manifest), parse_config(CONFIG))
    assert [(f.ado_id, f.code) for f in report.findings] == [(4, "no-goal")]
    assert (report.checked, report.skipped) == (1, 3)


def test_only_features_are_checked(tmp_path: Path) -> None:
    srs = feature(2, goal=None, Custom__OriginDate=None)
    srs["fields"]["System.WorkItemType"] = "Requirement"
    srs["relations"].append(rel(PARENT, 1))
    assert codes(tmp_path, [feature(1), goal_item(900), srs]) == {}


def test_cli_prints_no_title_description_or_values(tmp_path: Path, capsys) -> None:
    items = [
        feature(1, goal=None, Custom__OriginKind="Acme escalation"),
        feature(2, Custom__OriginDate="from Acme 2026"),
        goal_item(900),
    ]
    manifest = capture_set(tmp_path, items)
    config = tmp_path / "intake.yaml"
    config.write_text(CONFIG, encoding="utf-8")
    assert main(["intake", "--capture", str(manifest), "--config", str(config)]) == 0
    out, err = capsys.readouterr()
    assert out.splitlines() == [
        "#1 BRQ-1\tunknown-origin-kind\tthe origin kind is not one of the allowed kinds",
        "#1 BRQ-1\tno-goal\tneither a goal link nor the serves-no-goal tag",
        "#2 BRQ-2\tbad-origin-date\tthe origin date is not a date",
    ]
    assert "3 findings" in err
    assert (
        "2 Feature(s) in release iterations: 1 link to a goal, 0 serve no goal (tag), "
        "1 have neither; 0 outside the release iterations skipped"
    ) in err
    for secret in ("Acme", SECRET_TITLE, SECRET_TEXT, "Doe"):
        assert secret not in out + err


def test_cli_bad_input_exits_2(tmp_path: Path, capsys) -> None:
    manifest = capture_set(tmp_path, [feature(1)])
    config = tmp_path / "intake.yaml"
    config.write_text("release_iteration_roots: []\n", encoding="utf-8")
    args = ["intake", "--capture", str(manifest), "--config", str(config)]
    assert main(args) == 2
    config.write_text(CONFIG, encoding="utf-8")
    (tmp_path / "brq.json").write_text("{}", encoding="utf-8")  # digest no longer matches
    assert main(args) == 2
    assert main(["intake", "--capture", str(manifest), "--config", str(tmp_path / "no")]) == 2


@pytest.mark.parametrize(
    "text",
    [
        "[]",
        CONFIG.replace("release_iteration_roots", "release_roots"),
        CONFIG.replace("  kinds: [customer, market, internal]\n", ""),
        CONFIG.replace("[customer, market, internal]", "[customer, Customer]"),
        CONFIG.replace("[customer, market, internal]", "[]"),
        CONFIG.replace("  no_goal_tag: serves-no-goal\n", ""),
        CONFIG.replace("work_item_type: Goal", "work_item_type: ''"),
        CONFIG + "extra: 1\n",
        CONFIG.replace("no_goal_tag: serves-no-goal", "no_goal_tag: 'serves; no goal'"),
        CONFIG.replace("['Platform\\Releases']", "[' ']"),
        "release_iteration_roots: [':'\n",
    ],
)
def test_bad_config_is_refused(text: str) -> None:
    with pytest.raises(IntakeError):
        parse_config(text)


def test_goal_type_is_optional(tmp_path: Path) -> None:
    config = parse_config(CONFIG.replace("  work_item_type: Goal\n", ""))
    items = [feature(1, goal=50), goal_item(50, "Epic")]
    report = intake_report(load_manifest(capture_set(tmp_path, items)), config)
    assert report.findings == []


def test_goal_type_ignores_case(tmp_path: Path) -> None:
    config = parse_config(CONFIG.replace("work_item_type: Goal", "work_item_type: goal"))
    report = intake_report(
        load_manifest(capture_set(tmp_path, [feature(1), goal_item(900)])), config
    )
    assert report.findings == []
