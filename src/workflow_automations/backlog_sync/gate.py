"""The classification gate between resolution and writing (BS-003).

See docs/specs/backlog-sync.md "Classification gate". For every spec item the export
would write, the gate decides:

1. **Scope**: project, area path and type from ``policy.yaml``; an item outside it is
   held back (``reference`` in private coverage) and gets no full file.
2. **Fields**: only allowlisted source fields reach the item file.
3. **Tier**: the Disclosure field, else the disclosure tags (``disclosure.tags``, read
   from ``System.Tags``), else the longest matching area default, else the fallback.
   Both tags, or a tag that disagrees with the field, give restricted and a note.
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
   source values, the digest of the classification inputs (Disclosure value, disclosure
   tags when they are read, area path, type, project, alias table versions) and the
   policy version all match. Otherwise it is stale: the item is held and queued again.

The gate writes ``review-queue.tsv`` (private: it can quote matched review text, never
a hard-rule match) and ``gate.json`` into staging. Its findings are advice there; the
publisher (BS-011) is what refuses.
"""

from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import re
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from workflow_automations.backlog_sync.capture import SPEC_TYPES, Record, Resolution, tsv_cell
from workflow_automations.backlog_sync.html_md import (
    Converted,
    convert_html,
    convert_steps,
    plain_view,
)
from workflow_automations.backlog_sync.identity import Registry
from workflow_automations.backlog_sync.model import valid_uid
from workflow_automations.backlog_sync.policy import Policy, Rule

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
    records: dict[int, Record]  # gated copies: allowlisted, aliased title and LikeC4
    rendered: dict[int, dict[str, Converted]]  # ado id -> field -> final markdown
    hidden: dict[int, frozenset[str]] = field(default_factory=dict)  # numbers not cleared
    redacted: dict[int, dict[str, list[str]]] = field(default_factory=dict)  # where -> why
    meta: dict[int, tuple[str, str, str, str, str]] = field(default_factory=dict)
    numbers: dict[int, str] = field(default_factory=dict)  # every reached item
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


def disclosure_tier(record: Record, policy: Policy, notes: list[str]) -> str:
    """The Disclosure field, then the disclosure tags, then the area default, then the
    fallback. Both tags, or a tag that disagrees with the field, give restricted."""
    value = record.fields.get(policy.disclosure_field)
    tagged = policy.tag_tiers(record.fields.get("System.Tags"))
    if len(tagged) > 1:
        notes.append(f"#{record.ado_id}: both disclosure tags are set; treated as restricted")
        return "restricted"
    if value is None or (isinstance(value, str) and not value.strip()):
        if tagged:
            return tagged[0]
        return policy.default_tier(record.fields.get("System.AreaPath"))
    text = str(value).strip().lower()
    if text not in ("open", "restricted"):
        notes.append(f"#{record.ado_id}: Disclosure {value!r} is unknown; treated as restricted")
        return "restricted"
    if tagged and tagged[0] != text:
        notes.append(
            f"#{record.ado_id}: Disclosure {value!r} disagrees with the "
            f"{policy.disclosure_tags[tagged[0]]!r} tag; treated as restricted"
        )
        return "restricted"
    return text


def title_hits(title: str, policy: Policy) -> list[str]:
    """The rules that would stop a plain-text title from being shown in the open: hard and
    review rule ids, ``alias-name`` for an alias-table name, and ``alias-name-in-number``
    for one inside an identifier the title cites. Read on the title and on
    the title with HTML entities decoded. The execution view (BS-022) uses it for Task and
    Bug titles, which the export never gates."""
    views = [("title", title), ("title", html.unescape(title))]
    ids, _, _ = _hits(list(policy.rules), views)
    if any(policy.alias_names(text) for _, text in views):
        ids.append("alias-name")
    # As ``number_hits`` reads an identifier: a cited SRS-ACME-CORP-1 names Acme Corp.
    elif any(policy.alias_names(re.sub(r"[-_.]", " ", text)) for _, text in views):
        ids.append("alias-name-in-number")
    return ids


def _units(record: Record, number: str, policy: Policy, likec4_field: str) -> dict[str, str]:
    """Every gated source value by where it would appear: number, title, fields, LikeC4."""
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


def _render(units: dict[str, str], transform: Callable[[str], str] | None) -> dict[str, Any]:
    """The values the exporter emits: plain values transformed, fields converted."""
    out: dict[str, Any] = {}
    for where, value in units.items():
        if where == "number":
            out[where] = value  # identity: never rewritten
        elif where in FIELD_SOURCES:
            convert = convert_steps if where == "Steps" else convert_html
            out[where] = convert(value, transform)
        else:
            out[where] = transform(value) if transform else value
    return out


_MARKS = re.compile(r"[*`]+|(?<!\w)_+|_+(?!\w)")


def _final(rendered: dict[str, Any]) -> list[tuple[str, str]]:
    """What a reader of the output sees: unescaped, and once more without emphasis marks,
    so that a name split by markup (``**Acme** Corp``) is still read as one."""
    views: list[tuple[str, str]] = []
    for where, value in rendered.items():
        if isinstance(value, Converted):
            plain = plain_view(value.markdown)
            views += [(where, plain), (where, _MARKS.sub("", plain))]
        else:
            views.append((where, value))
    return views


def _views(units: dict[str, str], rendered: dict[str, Any]) -> list[tuple[str, str]]:
    """Every text a scanner must read: source, decoded source and final rendered value."""
    views: list[tuple[str, str]] = []
    for where, value in units.items():
        views += [(where, value), (where, html.unescape(value))]
    return views + _final(rendered)


def _hits(
    rules: list[Rule], views: list[tuple[str, str]]
) -> tuple[list[str], list[str], list[str]]:
    ids: list[str] = []
    where_hit: list[str] = []
    found: list[str] = []
    for rule in rules:
        for where, text in views:
            matches = rule.matches(text)
            if not matches:
                continue
            for item, bucket in ((rule.id, ids), (where, where_hit)):
                if item not in bucket:
                    bucket.append(item)
            for m in matches:
                if m not in found:
                    found.append(m)
    return ids, where_hit, found


def number_hits(number: str, policy: Policy) -> tuple[bool, list[str]]:
    """(hard hit, review rule ids) for an item number, which every path and link shows."""
    hard = any(r.matches(number) for r in policy.rules if r.hard)
    review = []
    if policy.alias_names(re.sub(r"[-_.]", " ", number)):  # SRS-ACME-CORP-1
        review.append("alias-name-in-number")
    review += [r.id for r in policy.rules if not r.hard and r.matches(number)]
    return hard, review


def _gated_record(
    record: Record, rendered: dict[str, Any], policy: Policy, likec4_field: str
) -> Record:
    fields = {k: v for k, v in record.fields.items() if k in STRUCTURAL}
    if "title" in rendered:
        fields["System.Title"] = rendered["title"]
    for name, source in FIELD_SOURCES.items():
        if name in rendered:
            fields[source] = record.fields[source]  # the source; output is in ``rendered``
    if "likec4" in rendered:
        fields[likec4_field] = rendered["likec4"]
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
    tier = disclosure_tier(record, policy, result.notes)
    result.tiers[ado_id] = tier
    outside = policy.in_scope(record.fields)
    units = _units(record, number, policy, likec4_field)
    fields_sha = _sha(units)
    inputs: dict[str, Any] = {
        "disclosure": record.fields.get(policy.disclosure_field),
        "area": record.fields.get("System.AreaPath"),
        "type": record.fields.get("System.WorkItemType"),
        "project": record.fields.get("System.TeamProject"),
        "aliases": policy.alias_versions(),
    }
    if policy.disclosure_tags is not None:  # only then, so older decisions stay current
        inputs["disclosure_tags"] = policy.tag_tiers(record.fields.get("System.Tags"))
    inputs_sha = _sha(inputs)
    current = decision is not None and (
        decision.fields_sha256,
        decision.inputs_sha256,
        decision.policy_version,
    ) == (fields_sha, inputs_sha, policy.version)

    # The number shows in paths, links and stubs, so it is cleared on its own.
    number_hard, number_review = number_hits(number, policy)
    if number_hard:
        result.hidden[ado_id] = frozenset({"open", "restricted"})
    elif number_review and not (current and decision.decision == "export"):
        result.hidden[ado_id] = frozenset({"open"})

    result.meta[ado_id] = (uid, number, tier, fields_sha, inputs_sha)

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

    hard_rules = [r for r in policy.rules if r.hard]
    used: dict[str, list[str]] = {}

    def alias(text: str, where: str) -> str:
        new, aliases = policy.substitute(text)
        for a in aliases:
            reason = f"alias {a}"
            if reason not in used.setdefault(where, []):
                used[where].append(reason)
        return new

    # Hard rules read the source, the decoded source and what an Open export would emit.
    is_open = tier == "open"
    rendered: dict[str, Any] = {}
    for where, value in units.items():
        transform = (lambda t, w=where: alias(t, w)) if is_open else None
        rendered.update(_render({where: value}, transform))
    hard_ids, hard_where, _ = _hits(hard_rules, _views(units, rendered))
    if hard_ids:
        result.held[ado_id] = f"hard exclusion: {', '.join(hard_ids)}"
        if current and decision.decision in ("export", "redact"):
            status = "refused"
            result.refused.append(
                f"{number} ({uid}): {decision.decision} refused, hard exclusion "
                f"{', '.join(hard_ids)} cannot be overridden"
            )
        else:
            status = "stale" if decision is not None and not current else "hard"
        queue(status, hard_ids, hard_where, [])  # never copy a hard match
        return

    review_rules: list[str] = []
    review_where: list[str] = []
    matches: list[str] = []
    if is_open:
        final = _final(rendered)
        review_rules, review_where, matches = _hits([r for r in policy.rules if not r.hard], final)
        left = [(w, e.name) for w, text in final for e in policy.alias_names(text)]
        if number_review:
            for rid in number_review:
                if rid not in review_rules:
                    review_rules.append(rid)
            if "number" not in review_where:
                review_where.append("number")
        elif left:  # a name the substitution could not reach, e.g. split by markup
            review_rules.append("alias-name-remains")
            for w, name in left:
                if w not in review_where:
                    review_where.append(w)
                if name not in matches:
                    matches.append(name)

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
        patterns = [r for r in policy.rules if not r.hard and r.id in review_rules]

        def redact(text: str, where: str) -> str:
            new = alias(text, where)
            for rule in patterns:
                replaced = rule.pattern.sub(decision.replacement, new)
                if replaced != new:
                    new = replaced
                    reason = f"redact {rule.id}"
                    if reason not in used.setdefault(where, []):
                        used[where].append(reason)
            return new

        rendered = {}
        for where, value in units.items():
            rendered.update(_render({where: value}, lambda t, w=where: redact(t, w)))
        # The redacted output is new text: every rule reads it again.
        final = _final(rendered)
        bad_hard, bad_where, _ = _hits(hard_rules, final)
        if bad_hard:
            result.held[ado_id] = f"redaction introduces hard exclusion: {', '.join(bad_hard)}"
            result.refused.append(
                f"{number} ({uid}): redact refused, its replacement matches hard exclusion "
                f"{', '.join(bad_hard)}"
            )
            queue("refused", bad_hard, bad_where, [])
            return
        left_ids, _, _ = _hits([r for r in policy.rules if not r.hard], final)
        if left_ids or any(policy.alias_names(t) for _, t in final):
            result.held[ado_id] = "redaction left matches in the rendered text"
            queue("pending", review_rules, review_where, matches)
            return

    result.records[ado_id] = _gated_record(record, rendered, policy, likec4_field)
    if any(used.values()):
        result.redacted[ado_id] = {w: r for w, r in used.items() if r}
    fields_out: dict[str, Converted] = {}
    for where in FIELD_SOURCES:
        if where in rendered:
            conv: Converted = rendered[where]
            if used.get(where):
                conv.fidelity = "redacted"
                conv.reasons = [*used[where], *conv.reasons]
            fields_out[where] = conv
    result.rendered[ado_id] = fields_out


def _token(text: str) -> str:
    return re.sub(r"[-_.\s]+", "-", text.upper())


def _hold_mentions(result: GateResult, policy: Policy) -> None:
    """Hold every item whose rendered text names an identifier its tree must not show.

    Clearing a number is not the mentioning item's decision to make, so no decision on
    it lifts this hold; it ends when the number is cleared or the text changes.
    """
    numbers: dict[str, dict[str, str]] = {"open": {}, "restricted": {}}
    for ado_id, trees in result.hidden.items():
        number = result.numbers[ado_id]
        for tree in trees:
            numbers[tree][_token(number)] = number
    patterns = {}
    for tree, found in numbers.items():
        if found:
            alternatives = "|".join(re.escape(t) for t in sorted(found, key=len, reverse=True))
            patterns[tree] = re.compile(rf"(?<![A-Z0-9])(?:{alternatives})(?![A-Z0-9])")
    hard_numbers = {result.numbers[a] for a, trees in result.hidden.items() if len(trees) == 2}
    for ado_id in sorted(result.rendered):
        uid, number, tier, fields_sha, inputs_sha = result.meta[ado_id]
        pattern = patterns.get(tier)
        if pattern is None:
            continue
        record = result.records[ado_id]
        texts = _final(dict(result.rendered[ado_id]))  # fields as written
        texts += [  # title and LikeC4 as written, and the field sources
            (k, v) for k, v in record.fields.items() if k not in STRUCTURAL and isinstance(v, str)
        ]
        where_hit: list[str] = []
        named: list[str] = []
        for where, text in texts:
            for match in pattern.finditer(_token(text)):
                original = numbers[tier][match.group(0)]
                if where not in where_hit:
                    where_hit.append(where)
                if original not in named:
                    named.append(original)
        if not where_hit:
            continue
        hard = bool(hard_numbers & set(named))
        result.held[ado_id] = "names an identifier under review"
        del result.records[ado_id], result.rendered[ado_id]
        result.redacted.pop(ado_id, None)
        result.queue.append(
            QueueRow(
                uid,
                number,
                tier,
                "pending",
                ["hidden-identifier"],
                where_hit,
                [] if hard else named,  # never copy a hard-hidden number
                fields_sha,
                inputs_sha,
                policy.version,
            )
        )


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
        binding = registry.bindings[(key, ado_id)]
        uid, number = binding.uid, binding.number
        result.numbers[ado_id] = number
        if item.disposition != "exported" or item.ado_type not in SPEC_TYPES:
            # Neighbours and stubs still show their number wherever they are mentioned.
            hard, review = number_hits(number, policy)
            if hard:
                result.hidden[ado_id] = frozenset({"open", "restricted"})
            elif review:
                result.hidden[ado_id] = frozenset({"open"})
            continue
        record = resolution.records[ado_id]
        seen.add(uid)
        _gate_one(result, ado_id, record, uid, number, policy, decisions.get(uid), likec4_field)

    _hold_mentions(result, policy)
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
    "disclosure_tier",
    "load_decisions",
    "queue_text",
    "run_gate",
    "title_hits",
    "write_gate",
]
