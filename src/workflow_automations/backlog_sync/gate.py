"""The classification gate between resolution and writing (BS-003).

See docs/specs/backlog-sync.md "Classification gate". For every spec item the export
would write, the gate decides:

1. **Scope**: project, area path and type from ``policy.yaml``; an item outside it is
   held back (``reference`` in private coverage) and gets no full file.
2. **Fields**: only allowlisted source fields reach the item file.
3. **Tier**: the Disclosure field, else the longest matching area default, else the
   fallback.
4. **Scanner**: hard rules (built-in secrets and addresses, plus the policy's
   infrastructure rules) run on every gated value of every item, whatever its tier, and
   hold it in both tiers. No decision overrides them; an ``export`` or ``redact``
   decision for such an item is refused and reported.
5. **Aliases**: in Open items, every alias-table name in the title, fields and LikeC4
   value is replaced by its alias (fidelity ``redacted``). A name inside the item
   number cannot be replaced and is a review hit.
6. **Review**: review rules run on the aliased text of Open items. A hit holds the item
   until a person decides ``export``, ``redact`` or ``keep-out``.
7. **Bound decisions**: a decision counts only while its uid, the digest of the gated
   source values, the digest of the classification inputs (Disclosure value, area path,
   type, project, alias table versions) and the policy version all match. Otherwise
   it is stale: the item is held and queued again.

The gate writes ``review-queue.tsv`` (private: it can quote matched review text, never
a hard-rule match) and ``gate.json`` into staging. Its findings are advice there; the
publisher (BS-011) is what refuses.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import re
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from workflow_automations.backlog_sync.capture import SPEC_TYPES, Record, Resolution, tsv_cell
from workflow_automations.backlog_sync.identity import Registry
from workflow_automations.backlog_sync.model import valid_uid
from workflow_automations.backlog_sync.policy import Policy

FIELD_SOURCES = {
    "Description": "System.Description",
    "AcceptanceCriteria": "Microsoft.VSTS.Common.AcceptanceCriteria",
    "Steps": "Microsoft.VSTS.TCM.Steps",
}
# Fields the export needs for structure, never written as text.
STRUCTURAL = (
    "System.Id",
    "System.Rev",
    "System.WorkItemType",
    "System.AreaPath",
    "System.TeamProject",
)
DECISIONS = ("export", "redact", "keep-out")
DECISION_HEADER = ("uid", "decision", "fields_sha256", "inputs_sha256", "policy_version")
QUEUE_HEADER = (
    "uid",
    "number",
    "tier",
    "status",
    "rules",
    "where",
    "matches",
    "fields_sha256",
    "inputs_sha256",
    "policy_version",
)
DEFAULT_REPLACEMENT = "[redacted]"


class GateError(ValueError):
    """The decisions file cannot be used; nothing is gated with it."""


@dataclass(frozen=True)
class Decision:
    uid: str
    decision: str
    fields_sha256: str
    inputs_sha256: str
    policy_version: str
    replacement: str = DEFAULT_REPLACEMENT


@dataclass
class QueueRow:
    uid: str
    number: str
    tier: str
    status: str  # pending, stale, hard, refused
    rules: list[str]
    where: list[str]
    matches: list[str]
    fields_sha256: str
    inputs_sha256: str
    policy_version: str


@dataclass
class GateResult:
    tiers: dict[int, str]  # every gated item, held or not
    held: dict[int, str]  # ado id -> why the gate holds it back
    records: dict[int, Record]  # gated copies: allowlisted, aliased, redacted
    redacted: dict[int, dict[str, list[str]]]  # ado id -> field -> reasons
    queue: list[QueueRow] = field(default_factory=list)
    refused: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    withhold_kinds: frozenset[str] = frozenset()
    withhold_areas: tuple[str, ...] = ()


def _sha(value: Any) -> str:
    text = json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def load_decisions(path: Path) -> dict[str, Decision]:
    """Read a decisions TSV: the queue's digests copied beside a decision."""
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise GateError(f"{path}: cannot read ({exc.strerror or exc})") from exc
    rows = list(csv.reader(io.StringIO(text), delimiter="\t", quoting=csv.QUOTE_NONE))
    rows = [r for r in rows if r and not (len(r) == 1 and not r[0].strip())]
    if not rows:
        raise GateError(f"{path}: empty; expected a header line")
    header = tuple(rows[0])
    if header not in (DECISION_HEADER, (*DECISION_HEADER, "replacement")):
        raise GateError(f"{path}: header must be {' '.join(DECISION_HEADER)} [replacement]")
    decisions: dict[str, Decision] = {}
    for line, row in enumerate(rows[1:], start=2):
        if len(row) != len(header):
            raise GateError(f"{path}:{line}: expected {len(header)} columns, got {len(row)}")
        values = dict(zip(header, row, strict=True))
        uid, decision = values["uid"], values["decision"]
        if not valid_uid(uid):
            raise GateError(f"{path}:{line}: {uid!r} is not a canonical lowercase UUIDv7")
        if decision not in DECISIONS:
            raise GateError(f"{path}:{line}: decision must be one of {', '.join(DECISIONS)}")
        for key in ("fields_sha256", "inputs_sha256"):
            if not re.fullmatch(r"[0-9a-f]{64}", values[key]):
                raise GateError(f"{path}:{line}: {key} must be a lowercase SHA-256")
        if not values["policy_version"].strip():
            raise GateError(f"{path}:{line}: policy_version is empty")
        if uid in decisions:
            raise GateError(f"{path}:{line}: a second decision for {uid}")
        replacement = values.get("replacement") or DEFAULT_REPLACEMENT
        if decision != "redact" and values.get("replacement"):
            raise GateError(f"{path}:{line}: a replacement only goes with redact")
        decisions[uid] = Decision(
            uid,
            decision,
            values["fields_sha256"],
            values["inputs_sha256"],
            values["policy_version"],
            replacement,
        )
    return decisions


def _tier(record: Record, policy: Policy, notes: list[str]) -> str:
    value = record.fields.get(policy.disclosure_field)
    if value is None or (isinstance(value, str) and not value.strip()):
        return policy.default_tier(record.fields.get("System.AreaPath"))
    text = str(value).strip().lower()
    if text in ("open", "restricted"):
        return text
    notes.append(f"#{record.ado_id}: Disclosure {value!r} is unknown; treated as restricted")
    return "restricted"


def _units(record: Record, number: str, policy: Policy, likec4_field: str) -> dict[str, str]:
    """Every gated value by where it would appear: number (paths), title, fields, LikeC4."""
    units = {"number": number}
    allowed = set(policy.fields)
    title = record.fields.get("System.Title")
    if "System.Title" in allowed and title is not None:
        units["title"] = str(title)
    for name, source in FIELD_SOURCES.items():
        value = record.fields.get(source)
        if source in allowed and value is not None:
            units[name] = str(value)
    likec4 = record.fields.get(likec4_field)
    if likec4_field in allowed and likec4 is not None:
        units["likec4"] = str(likec4)
    return units


def _gated_record(
    record: Record, units: dict[str, str], policy: Policy, likec4_field: str
) -> Record:
    fields = {k: v for k, v in record.fields.items() if k in STRUCTURAL}
    if "title" in units:
        fields["System.Title"] = units["title"]
    for name, source in FIELD_SOURCES.items():
        if name in units:
            fields[source] = units[name]
    if "likec4" in units:
        fields[likec4_field] = units["likec4"]
    return replace(record, fields=fields)


def _gate_one(
    result: GateResult,
    ado_id: int,
    record: Record,
    uid: str,
    number: str,
    policy: Policy,
    decision: Decision | None,
    likec4_field: str,
) -> None:
    """Classify one item into ``result``."""
    tier = _tier(record, policy, result.notes)
    result.tiers[ado_id] = tier
    outside = policy.in_scope(record.fields)
    units = _units(record, number, policy, likec4_field)
    fields_sha = _sha(units)
    inputs_sha = _sha(
        {
            "disclosure": record.fields.get(policy.disclosure_field),
            "area": record.fields.get("System.AreaPath"),
            "type": record.fields.get("System.WorkItemType"),
            "project": record.fields.get("System.TeamProject"),
            "aliases": policy.alias_versions(),
        }
    )
    current = decision is not None and (
        decision.fields_sha256,
        decision.inputs_sha256,
        decision.policy_version,
    ) == (fields_sha, inputs_sha, policy.version)

    def queue(status: str, rules: list[str], where: list[str], matches: list[str]) -> None:
        result.queue.append(
            QueueRow(
                uid,
                number,
                tier,
                status,
                rules,
                where,
                matches,
                fields_sha,
                inputs_sha,
                policy.version,
            )
        )

    if outside:
        result.held[ado_id] = f"out of scope: {outside}"
        return

    hard_rules: list[str] = []
    hard_where: list[str] = []
    for rule in (r for r in policy.rules if r.hard):
        for where, text in units.items():
            if rule.matches(text):
                if rule.id not in hard_rules:
                    hard_rules.append(rule.id)
                if where not in hard_where:
                    hard_where.append(where)
    if hard_rules:
        result.held[ado_id] = f"hard exclusion: {', '.join(hard_rules)}"
        if current and decision.decision in ("export", "redact"):
            status = "refused"
            result.refused.append(
                f"{number} ({uid}): {decision.decision} refused, hard exclusion "
                f"{', '.join(hard_rules)} cannot be overridden"
            )
        else:
            status = "stale" if decision is not None and not current else "hard"
        queue(status, hard_rules, hard_where, [])  # never copy a hard match
        return

    gated = dict(units)
    reasons: dict[str, list[str]] = {}
    review_rules: list[str] = []
    review_where: list[str] = []
    matches: list[str] = []

    def hit(rule_id: str, where: str, found: list[str]) -> None:
        if rule_id not in review_rules:
            review_rules.append(rule_id)
        if where not in review_where:
            review_where.append(where)
        for text in found:
            if text not in matches:
                matches.append(text)

    if tier == "open":
        for where in [w for w in gated if w != "number"]:
            gated[where], used = policy.substitute(gated[where])
            if used:
                reasons.setdefault(where, []).extend(f"alias {a}" for a in used)
        in_number = policy.alias_names(re.sub(r"[-_.]", " ", number))  # SRS-ACME-CORP-1
        if in_number:
            hit("alias-name-in-number", "number", [e.name for e in in_number])
        for rule in (r for r in policy.rules if not r.hard):
            for where, text in gated.items():
                found = rule.matches(text)
                if found:
                    hit(rule.id, where, found)

    if decision is not None and not current:
        result.held[ado_id] = "review decision is stale"
        queue("stale", review_rules, review_where, matches)
        return
    if current and decision.decision == "keep-out":
        result.held[ado_id] = "kept out by review"
        return
    if review_rules and not current:
        result.held[ado_id] = f"review pending: {', '.join(review_rules)}"
        queue("pending", review_rules, review_where, matches)
        return
    if current and decision.decision == "redact" and review_rules:
        if "number" in review_where:
            result.held[ado_id] = "review hit in the number cannot be redacted"
            queue("pending", review_rules, review_where, matches)
            return
        for rule in (r for r in policy.rules if not r.hard and r.id in review_rules):
            for where in list(gated):
                new = rule.pattern.sub(decision.replacement, gated[where])
                if new != gated[where]:
                    gated[where] = new
                    reasons.setdefault(where, []).append(f"redact {rule.id}")

    result.records[ado_id] = _gated_record(record, gated, policy, likec4_field)
    if reasons:
        result.redacted[ado_id] = reasons


def run_gate(
    resolution: Resolution,
    registry: Registry,
    policy: Policy,
    decisions: dict[str, Decision] | None = None,
    likec4_field: str = "Custom.LikeC4",
) -> GateResult:
    """Classify every spec item the export would write; nothing is written."""
    decisions = decisions or {}
    key = resolution.collection
    result = GateResult(
        {}, {}, {}, {}, withhold_kinds=policy.withhold_kinds, withhold_areas=policy.withhold_areas
    )
    seen: set[str] = set()
    for ado_id in sorted(resolution.items):
        item = resolution.items[ado_id]
        if item.disposition != "exported" or item.ado_type not in SPEC_TYPES:
            continue
        record = resolution.records[ado_id]
        binding = registry.bindings[(key, ado_id)]
        uid, number = binding.uid, binding.number
        seen.add(uid)
        _gate_one(result, ado_id, record, uid, number, policy, decisions.get(uid), likec4_field)

    for uid in sorted(set(decisions) - seen):
        result.notes.append(f"decision for {uid} matches no gated item")
    result.queue.sort(key=lambda r: (r.status, r.number, r.uid))
    return result


def queue_text(rows: list[QueueRow]) -> str:
    lines = ["\t".join(QUEUE_HEADER)]
    for r in rows:
        cells = [
            r.uid,
            r.number,
            r.tier,
            r.status,
            ",".join(r.rules),
            ",".join(r.where),
            " | ".join(r.matches),
            r.fields_sha256,
            r.inputs_sha256,
            r.policy_version,
        ]
        lines.append("\t".join(tsv_cell(c) for c in cells))
    return "\n".join(lines) + "\n"


def write_gate(staging: Path, result: GateResult, policy: Policy, uid: dict[int, str]) -> None:
    (staging / "review-queue.tsv").write_text(queue_text(result.queue), encoding="utf-8")
    counts: dict[str, int] = {}
    for row in result.queue:
        counts[row.status] = counts.get(row.status, 0) + 1
    summary = {
        "policy_version": policy.version,
        "alias_tables": policy.alias_versions(),
        "held": {uid[a]: r for a, r in sorted(result.held.items(), key=lambda kv: uid[kv[0]])},
        "redacted": {
            uid[a]: {f: rs for f, rs in sorted(fields.items())}
            for a, fields in sorted(result.redacted.items(), key=lambda kv: uid[kv[0]])
        },
        "queue": dict(sorted(counts.items())),
        "refused": result.refused,
        "notes": result.notes,
    }
    (staging / "gate.json").write_text(
        json.dumps(summary, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )


__all__ = [
    "DECISIONS",
    "Decision",
    "FIELD_SOURCES",
    "GateError",
    "GateResult",
    "QueueRow",
    "load_decisions",
    "queue_text",
    "run_gate",
    "write_gate",
]
