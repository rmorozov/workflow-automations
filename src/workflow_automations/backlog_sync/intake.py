"""Intake report: BRQs in a release iteration without an origin or a goal (BS-024).

See docs/specs/backlog-sync.md "Capture set" and docs/specs/value-stream.md "ADO setup
and open points". Origin and goals live in ADO, where the analysis team works, so they
are checked on the captured work items, never on item files. A Feature (a BRQ) whose
own iteration is in a release iteration is reported when it lacks an origin date or
kind, when its date is malformed or after the capture, when its kind is not an allowed
one, when it neither links to a goal nor has the "serves no goal" tag, or when it has
both. The report is advice. It prints ADO IDs, readable numbers and finding codes only:
never a title, a description, the origin reference or a field value.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import yaml

from workflow_automations.ado_common.workitem import relation_target_id
from workflow_automations.backlog_sync.capture import (
    Manifest,
    Record,
    deduplicate,
    load_captures,
)
from workflow_automations.backlog_sync.footer import is_release_iteration

BRQ_TYPE = "Feature"

# Finding codes, in the order they are printed for one Feature.
CODES = (
    "no-origin-date",
    "bad-origin-date",
    "future-origin-date",
    "no-origin-kind",
    "unknown-origin-kind",
    "no-goal",
    "goal-and-no-goal-tag",
)

MESSAGES = {
    "no-origin-date": "no origin date",
    "bad-origin-date": "the origin date is not a date",
    "future-origin-date": "the origin date is after the capture",
    "no-origin-kind": "no origin kind",
    "unknown-origin-kind": "the origin kind is not one of the allowed kinds",
    "no-goal": "neither a goal link nor the serves-no-goal tag",
    "goal-and-no-goal-tag": "a goal link and the serves-no-goal tag",
}


class IntakeError(ValueError):
    """The config or the captures cannot be read; nothing is reported."""


@dataclass(frozen=True)
class Config:
    """Where origin and goals live in ADO; chosen on the owner's process."""

    release_roots: tuple[str, ...]
    date_field: str
    kind_field: str
    kinds: frozenset[str]  # casefolded
    goal_link: str
    no_goal_tag: str  # casefolded
    goal_type: str | None = None  # casefolded


def parse_config(text: str, where: str = "intake.yaml") -> Config:
    """Read the intake config; unknown keys and malformed values are errors."""
    try:
        doc = yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise IntakeError(f"{where}: not YAML: {exc}") from exc
    if not isinstance(doc, dict):
        raise IntakeError(f"{where}: the config is not a mapping")

    def keys(where_map: Any, label: str, required: set[str], optional: set[str]) -> dict:
        if not isinstance(where_map, dict):
            raise IntakeError(f"{where}: `{label}` must be a mapping")
        unknown = sorted(map(str, set(where_map) - required - optional))
        if unknown:
            raise IntakeError(f"{where}: unknown key(s) in `{label}`: {', '.join(unknown)}")
        missing = sorted(required - set(where_map))
        if missing:
            raise IntakeError(f"{where}: `{label}` needs {', '.join(missing)}")
        return where_map

    def name(value: Any, label: str) -> str:
        if not isinstance(value, str) or not value.strip() or value != value.strip():
            raise IntakeError(f"{where}: `{label}` must be a non-empty name")
        return value

    keys(doc, "(top level)", {"release_iteration_roots", "origin", "goal"}, set())
    roots = doc["release_iteration_roots"]
    if (
        not isinstance(roots, list)
        or not roots
        or not all(isinstance(r, str) and r.replace("/", "\\").strip("\\ ") for r in roots)
    ):
        raise IntakeError(f"{where}: `release_iteration_roots` must be a non-empty list of paths")
    origin = keys(doc["origin"], "origin", {"date_field", "kind_field", "kinds"}, set())
    kinds = origin["kinds"]
    if not isinstance(kinds, list) or not kinds:
        raise IntakeError(f"{where}: `origin.kinds` must be a non-empty list")
    folded = [name(k, "origin.kinds[]").casefold() for k in kinds]
    if len(set(folded)) != len(folded):
        raise IntakeError(f"{where}: `origin.kinds` lists a kind twice")
    goal = keys(doc["goal"], "goal", {"link_type", "no_goal_tag"}, {"work_item_type"})
    goal_type = goal.get("work_item_type")
    tag = name(goal["no_goal_tag"], "goal.no_goal_tag")
    if ";" in tag:
        raise IntakeError(f"{where}: `goal.no_goal_tag` cannot hold `;`, the tag separator")
    return Config(
        release_roots=tuple(roots),
        date_field=name(origin["date_field"], "origin.date_field"),
        kind_field=name(origin["kind_field"], "origin.kind_field"),
        kinds=frozenset(folded),
        goal_link=name(goal["link_type"], "goal.link_type"),
        no_goal_tag=tag.casefold(),
        goal_type=None if goal_type is None else name(goal_type, "goal.work_item_type").casefold(),
    )


def load_config(path: Path) -> Config:
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise IntakeError(f"{path}: cannot read config: {exc}") from exc
    return parse_config(text, str(path))


@dataclass(frozen=True)
class Finding:
    ado_id: int
    number: str
    code: str

    def __str__(self) -> str:
        label = f"#{self.ado_id}" + (f" {self.number}" if self.number else "")
        return f"{label}\t{self.code}\t{MESSAGES[self.code]}"


@dataclass
class Report:
    findings: list[Finding] = field(default_factory=list)
    checked: int = 0  # Features in a release iteration
    skipped: int = 0  # Features outside the release iterations
    with_goal: int = 0
    no_goal_tagged: int = 0  # the tag and no goal link
    without_goal: int = 0  # neither


def _utc(text: str, label: str) -> datetime:
    try:
        when = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError as exc:
        raise IntakeError(f"{label}: {text!r} is not an ISO 8601 time") from exc
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _origin_time(value: Any) -> datetime | None:
    """The origin date as a UTC time; None when it does not parse as a date or time."""
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=UTC)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day, tzinfo=UTC)
    if not isinstance(value, str):
        return None
    try:
        when = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo else when.replace(tzinfo=UTC)


def _blank(value: Any) -> bool:
    return value is None or (isinstance(value, str) and not value.strip())


def _tags(value: Any) -> set[str]:
    if not isinstance(value, str):
        return set()
    return {t.strip().casefold() for t in value.split(";") if t.strip()}


def check_feature(
    record: Record,
    config: Config,
    captured_at: datetime,
    type_of: dict[int, str],
) -> tuple[list[str], str]:
    """Finding codes for one Feature, and its goal state (goal, tag, none or both)."""
    codes: list[str] = []
    fields = record.fields
    raw_date = fields.get(config.date_field)
    if _blank(raw_date):
        codes.append("no-origin-date")
    else:
        when = _origin_time(raw_date)
        if when is None:
            codes.append("bad-origin-date")
        elif when > captured_at:
            codes.append("future-origin-date")
    kind = fields.get(config.kind_field)
    if _blank(kind):
        codes.append("no-origin-kind")
    elif not isinstance(kind, str) or kind.strip().casefold() not in config.kinds:
        codes.append("unknown-origin-kind")

    linked = False
    for rel in record.relations:
        if rel.get("rel") != config.goal_link:
            continue
        target = relation_target_id(rel.get("url"))
        if target is None or target == record.ado_id:
            continue
        known = type_of.get(target, "").casefold()
        # A goal outside the captures still counts; a captured item of another type does not.
        if config.goal_type is None or not known or known == config.goal_type:
            linked = True
            break
    tagged = config.no_goal_tag in _tags(fields.get("System.Tags"))
    if linked and tagged:
        codes.append("goal-and-no-goal-tag")
        state = "both"
    elif linked:
        state = "goal"
    elif tagged:
        state = "tag"
    else:
        codes.append("no-goal")
        state = "none"
    return codes, state


def intake_report(manifest: Manifest, config: Config) -> Report:
    """Check every captured Feature in a release iteration."""
    captures = load_captures(manifest)
    records, _ = deduplicate(captures)
    captured = {entry.id: _utc(entry.captured_at, f"capture {entry.id}") for entry, _ in captures}
    type_of: dict[int, str] = {}
    for _, snapshot in captures:
        for ado_id, fields in snapshot.linked.items():
            value = fields.get("System.WorkItemType")
            if isinstance(value, str) and value:
                type_of.setdefault(ado_id, value)
    for ado_id, record in records.items():
        if record.ado_type:
            type_of[ado_id] = record.ado_type

    report = Report()
    for ado_id in sorted(records):
        record = records[ado_id]
        if record.ado_type != BRQ_TYPE:
            continue
        iteration = record.fields.get("System.IterationPath")
        if not isinstance(iteration, str) or not is_release_iteration(
            iteration, config.release_roots
        ):
            report.skipped += 1
            continue
        report.checked += 1
        codes, state = check_feature(record, config, captured[record.capture], type_of)
        if state in ("goal", "both"):
            report.with_goal += 1
        elif state == "tag":
            report.no_goal_tagged += 1
        else:
            report.without_goal += 1
        number = record.fields.get(manifest.number_field) if manifest.number_field else None
        number = " ".join(number.split()) if isinstance(number, str) else ""
        for code in sorted(codes, key=CODES.index):
            report.findings.append(Finding(ado_id, number, code))
    return report


def summary(report: Report) -> Sequence[str]:
    count = len(report.findings)
    return (
        f"{count} finding{'s' if count != 1 else ''}",
        f"{report.checked} Feature(s) in release iterations: {report.with_goal} link to a goal, "
        f"{report.no_goal_tagged} serve no goal (tag), {report.without_goal} have neither; "
        f"{report.skipped} outside the release iterations skipped",
    )


__all__ = [
    "CODES",
    "Config",
    "Finding",
    "IntakeError",
    "Report",
    "intake_report",
    "load_config",
    "parse_config",
    "summary",
]
