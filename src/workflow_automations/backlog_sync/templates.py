"""Versioned item templates and the readiness gap report: ``backlog-sync readiness``.

A template (docs/specs/backlog-sync.md, "Item files", Templates) names the headings
expected inside an item's field sections, per item type and maturity (``intake`` or
``ready``), under a versioned name such as ``srs-ready@1``. An item claims one with its
``template`` key; an item that claims none, an imported one for instance, is measured
against the default for its type, the newest ``ready`` template, so the report says what
it lacks to be ready. The report only reads: it never rewrites an item to fit.

Criteria are the top-level list items of the ``AcceptanceCriteria`` field outside its
Verification section, each opened by a stable ID ``AC-<n>:``. With a base revision of the
same tree, a criterion whose text now sits under another ID is reported as renumbered.

Advice (BS-025), which never changes the exit code: a ready SRS that no TestCase tests.
"""

from __future__ import annotations

import difflib
import re
from dataclasses import dataclass
from pathlib import Path

from workflow_automations.backlog_sync.model import (
    CLOSING_FENCE_RE,
    FENCE_RE,
    Finding,
    Item,
    load_item,
)

ITEM_DIRS = ("spec", "test-cases")
GENERATED_DIRS = ("spec/elements",)
MATURITIES = ("intake", "ready")
TEMPLATE_NAME_RE = re.compile(r"^(?P<base>[a-z][a-z0-9]*-(?:intake|ready))@(?P<version>[1-9]\d*)$")
HEADING_RE = re.compile(r"^ {0,3}(#{1,6})(?:[ \t]+(.*?))?(?:[ \t]+#+)?[ \t]*$")
LIST_ITEM_RE = re.compile(r"^(?:[-*+]|\d{1,9}[.)])(?:[ \t]+(.*))?$")
CRITERION_RE = re.compile(r"^AC-([1-9]\d*):(?:\s|$)")
CRITERION_LIKE_RE = re.compile(r"^\W*AC\W*\d", re.IGNORECASE)
# A section or criterion whose first line starts with one of these is an open unknown:
# allowed at intake, a gap when ready. TBD, TBA, TODO and ``?`` are placeholders whatever
# follows them ("TBD, pending review", "TODO!", "TODO write this"). "Unknown" is one only
# alone or followed by punctuation ("Unknown." "Unknown, ask HW" "Unknown!"), so ordinary
# prose such as "Unknown errors are logged" is text.
PLACEHOLDER_RE = re.compile(r"^(?:(?:tbd|tba|todo)\b|\?|unknown(?:$|\s*[^\w\s]))", re.I)
SIMILAR = 0.85  # difflib ratio at which two criterion texts are the same criterion


@dataclass(frozen=True)
class Section:
    """One expected section: the heading names that satisfy it, the first is canonical."""

    names: tuple[str, ...]

    @property
    def label(self) -> str:
        return " or ".join(f'"{n}"' for n in self.names)


@dataclass(frozen=True)
class Template:
    """A versioned template for one item type and maturity.

    ``sections`` maps a field to the sections it must hold. ``contract_sections`` are
    added when the item has ``contract: true``, which also needs a non-empty ``idl``
    (the affected IDL) when ``contract_idl`` is set. ``criteria`` asks for at least one
    criterion with an ``AC-<n>:`` ID; well-formed, unique IDs are checked whenever the
    field has list items. ``allow_unknown`` lets a section say TBD or Unknown.
    """

    base: str
    version: int
    type: str
    maturity: str
    sections: dict[str, tuple[Section, ...]]
    contract_sections: dict[str, tuple[Section, ...]]
    contract_idl: bool
    criteria: bool
    allow_unknown: bool
    nonempty: tuple[str, ...] = ()

    @property
    def name(self) -> str:
        return f"{self.base}@{self.version}"


SCOPE = Section(("Scope",))
TRIGGER = Section(("Trigger", "Preconditions"))
BEHAVIOUR = Section(("Behaviour", "Behavior", "Observable behaviour", "Observable behavior"))
FAILURES = Section(("Failure cases", "Failures", "Error cases"))
VERIFICATION = Section(("Verification", "Verification method"))
COMPATIBILITY = Section(("Compatibility",))
CRITERIA_FIELD = "AcceptanceCriteria"
NON_CRITERIA_SECTIONS = (VERIFICATION,)

TEMPLATES: dict[str, Template] = {
    t.name: t
    for t in (
        Template(
            "srs-intake",
            1,
            "Requirement",
            "intake",
            {"Description": (SCOPE, BEHAVIOUR)},
            {},
            contract_idl=False,
            criteria=False,
            allow_unknown=True,
        ),
        Template(
            "srs-ready",
            1,
            "Requirement",
            "ready",
            {"Description": (SCOPE, TRIGGER, BEHAVIOUR, FAILURES), CRITERIA_FIELD: (VERIFICATION,)},
            {"Description": (COMPATIBILITY,)},
            contract_idl=True,
            criteria=True,
            allow_unknown=False,
        ),
        Template("feature-intake", 1, "Feature", "intake", {}, {}, False, False, True),
        Template("feature-ready", 1, "Feature", "ready", {}, {}, False, True, False),
        Template("story-intake", 1, "UserStory", "intake", {}, {}, False, False, True),
        Template("story-ready", 1, "UserStory", "ready", {}, {}, False, True, False),
        Template("tc-intake", 1, "TestCase", "intake", {}, {}, False, False, True),
        Template("tc-ready", 1, "TestCase", "ready", {}, {}, False, False, False, ("Steps",)),
        Template("epic-intake", 1, "Epic", "intake", {}, {}, False, False, True),
        Template("epic-ready", 1, "Epic", "ready", {}, {}, False, False, False),
    )
}


def default_template(item_type: str) -> Template:
    """The newest ``ready`` template of a type."""
    ready = [t for t in TEMPLATES.values() if t.type == item_type and t.maturity == "ready"]
    return max(ready, key=lambda t: t.version)


@dataclass(frozen=True)
class Heading:
    level: int
    text: str
    line: int


def _prose_lines(text: str) -> list[tuple[int, str | None]]:
    """Lines of field text with fenced code blanked to None, numbered from 1."""
    out: list[tuple[int, str | None]] = []
    fence: str | None = None
    for number, line in enumerate(text.splitlines(), start=1):
        if fence is not None:
            closer = CLOSING_FENCE_RE.match(line)
            if closer and closer.group(1)[0] == fence[0] and len(closer.group(1)) >= len(fence):
                fence = None
            out.append((number, None))
            continue
        opener = FENCE_RE.match(line)
        if opener:
            fence = opener.group(1)
            out.append((number, None))
            continue
        out.append((number, line))
    return out


def _norm_heading(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip().rstrip(":").strip()).casefold()


def sections_of(text: str) -> dict[str, list[str]]:
    """Map each ATX heading (normalized) of field text to its body lines.

    A section runs to the next heading of the same or a higher level, so ``### Normal``
    under ``## Behaviour`` stays part of Behaviour. Headings inside fenced code are text.
    Text before the first heading belongs to the key ``""``.
    """
    lines = _prose_lines(text)
    headings: list[tuple[int, int, str]] = []  # (index, level, normalized text)
    for index, (_, line) in enumerate(lines):
        if line is None:
            continue
        match = HEADING_RE.match(line)
        if match:
            headings.append((index, len(match.group(1)), _norm_heading(match.group(2) or "")))
    result: dict[str, list[str]] = {}
    first = headings[0][0] if headings else len(lines)
    result[""] = [line or "" for _, line in lines[:first]]
    for pos, (index, level, name) in enumerate(headings):
        end = len(lines)
        for later_index, later_level, _ in headings[pos + 1 :]:
            if later_level <= level:
                end = later_index
                break
        # Fenced lines become a non-blank marker, so a code block counts as content.
        body = [raw if raw is not None else "`" for _, raw in lines[index + 1 : end]]
        result.setdefault(name, body)
    return result


def _find(sections: dict[str, list[str]], section: Section) -> list[str] | None:
    for name in section.names:
        body = sections.get(_norm_heading(name))
        if body is not None:
            return body
    return None


def _is_placeholder(body: list[str]) -> bool:
    content = [line.strip() for line in body if line.strip()]
    return not content or bool(PLACEHOLDER_RE.match(content[0]))


@dataclass(frozen=True)
class Criterion:
    id: str
    text: str
    line: int


def criteria_of(text: str) -> tuple[list[Criterion], list[tuple[int, str]]]:
    """Criteria of an AcceptanceCriteria field and the list items lacking a valid ID.

    A criterion is a top-level list item (no indentation) outside fenced code and
    outside the Verification section, opened by ``AC-<n>:``. Its text runs over its
    continuation lines up to the next list item, heading or blank line.
    """
    criteria: list[Criterion] = []
    bad: list[tuple[int, str]] = []
    skip_level: int | None = None
    current: list[str] | None = None
    current_id = ""
    current_line = 0

    def close() -> None:
        nonlocal current
        if current is not None:
            criteria.append(Criterion(current_id, " ".join(current).strip(), current_line))
        current = None

    verification = {_norm_heading(n) for s in NON_CRITERIA_SECTIONS for n in s.names}
    for number, line in _prose_lines(text):
        if line is None:
            close()
            continue
        heading = HEADING_RE.match(line)
        if heading:
            close()
            level = len(heading.group(1))
            if skip_level is not None and level <= skip_level:
                skip_level = None
            if skip_level is None and _norm_heading(heading.group(2) or "") in verification:
                skip_level = level
            continue
        if skip_level is not None:
            continue
        if not line.strip():
            close()
            continue
        item = LIST_ITEM_RE.match(line)
        if item:
            close()
            body = (item.group(1) or "").strip()
            match = CRITERION_RE.match(body)
            if match:
                current_id = f"AC-{match.group(1)}"
                current = [body[match.end() :].strip()]
                current_line = number
            else:
                bad.append((number, body))
            continue
        if current is not None:
            current.append(line.strip())
    close()
    return criteria, bad


def gaps(item: Item, rel: str) -> list[Finding]:
    """Readiness gaps of one parsed item against its claimed or default template."""
    found: list[Finding] = []

    def gap(rule: str, detail: str) -> None:
        found.append(Finding(rel, rule, detail))

    claim = item.meta.get("template")
    if claim is None:
        template = default_template(item.type)
        how = f"{template.name} (default for {item.type})"
    else:
        match = TEMPLATE_NAME_RE.match(claim) if isinstance(claim, str) else None
        template = TEMPLATES.get(claim) if isinstance(claim, str) else None
        if template is None:
            if match is None:
                gap(
                    "template",
                    f"`template` must look like srs-ready@1, got {claim!r}",
                )
            else:
                known = sorted(n for n in TEMPLATES if n.startswith(match.group("base") + "@"))
                hint = f"; known: {', '.join(known)}" if known else ""
                gap("template", f"unknown template {claim}{hint}")
            return found
        if template.type != item.type:
            gap("template", f"{template.name} is a {template.type} template, not {item.type}")
            return found
        how = template.name

    contract = item.meta.get("contract") is True
    wanted: dict[str, list[Section]] = {f: list(s) for f, s in template.sections.items()}
    if contract:
        for field_name, extra in template.contract_sections.items():
            wanted.setdefault(field_name, []).extend(extra)

    parsed = {name: sections_of(text) for name, text in item.fields.items()}
    for field_name, expected in wanted.items():
        for section in expected:
            if field_name not in item.fields:
                gap("missing-section", f"{how} needs {section.label} in {field_name}")
                continue
            body = _find(parsed[field_name], section)
            if body is None:
                elsewhere = [f for f, s in parsed.items() if f != field_name and _find(s, section)]
                where = f" (found in {', '.join(sorted(elsewhere))})" if elsewhere else ""
                gap("missing-section", f"{how} needs {section.label} in {field_name}{where}")
            elif not template.allow_unknown and _is_placeholder(body):
                gap("unknown", f"{how}: {section.names[0]} in {field_name} is empty or TBD")

    if contract and template.contract_idl:
        idl = item.meta.get("idl")
        if not (isinstance(idl, list) and any(isinstance(v, str) and v.strip() for v in idl)):
            gap("affected-idl", f"{how}: a contract item names the affected IDL in `idl`")

    for field_name in template.nonempty:
        text = item.fields.get(field_name)
        if text is None or _is_placeholder(text.splitlines()):
            gap("unknown", f"{how}: {field_name} is missing, empty or TBD")

    criteria_text = item.fields.get(CRITERIA_FIELD)
    if criteria_text is not None:
        criteria, bad = criteria_of(criteria_text)
        for line, body in bad:
            hint = " (write it as AC-<n>: with n from 1, no leading zero)"
            what = "malformed criterion ID" if CRITERION_LIKE_RE.match(body) else "no criterion ID"
            gap("criterion-id", f"{CRITERIA_FIELD} line {line}: {what}{hint}: {body[:60]!r}")
        seen: dict[str, int] = {}
        for criterion in criteria:
            if criterion.id in seen:
                gap(
                    "criterion-id",
                    f"{criterion.id} appears twice ({CRITERIA_FIELD} lines "
                    f"{seen[criterion.id]} and {criterion.line})",
                )
            else:
                seen[criterion.id] = criterion.line
            if not template.allow_unknown and _is_placeholder([criterion.text]):
                gap(
                    "unknown",
                    f"{how}: {criterion.id} in {CRITERIA_FIELD} (line {criterion.line}) "
                    "is empty or TBD",
                )
        if template.criteria and not criteria and not bad:  # bad items are already named
            gap("criterion-id", f"{how} needs criteria with IDs AC-<n>: in {CRITERIA_FIELD}")
    elif template.criteria:
        gap("criterion-id", f"{how} needs criteria with IDs AC-<n>: in {CRITERIA_FIELD}")
    return found


def _norm_text(text: str) -> str:
    return re.sub(r"\s+", " ", text).strip().casefold()


def renumbered(base: Item, item: Item, rel: str) -> list[Finding]:
    """Criteria of ``item`` whose text sat under another ID in ``base`` (same uid).

    Criteria are paired one to one, so a base criterion matches at most one new one.
    Candidate pairs are taken greedily in this order: identical text under the same ID
    (unchanged, reserved first), identical text under another ID, similar text (difflib
    ratio at least 0.85, so a typo fixed in the same change still matches) under the
    same ID, then similar text under another ID; within a tier the higher ratio first.
    A pair with two different IDs is renumbered. Retiring an ID, rewording a criterion
    and adding one, even one close to a kept criterion, are not reported.
    """
    old, _ = criteria_of(base.fields.get(CRITERIA_FIELD, ""))
    new, _ = criteria_of(item.fields.get(CRITERIA_FIELD, ""))
    candidates: list[tuple[int, float, int, int]] = []  # (tier, -ratio, old index, new index)
    for i, before in enumerate(old):
        old_text = _norm_text(before.text)
        for j, after in enumerate(new):
            new_text = _norm_text(after.text)
            same_id = before.id == after.id
            if old_text == new_text:
                candidates.append((0 if same_id else 1, -1.0, i, j))
                continue
            ratio = difflib.SequenceMatcher(None, old_text, new_text).ratio()
            if ratio >= SIMILAR:
                candidates.append((2 if same_id else 3, -ratio, i, j))
    used_old: set[int] = set()
    used_new: set[int] = set()
    pairs: list[tuple[int, int]] = []
    for _, _, i, j in sorted(candidates):
        if i in used_old or j in used_new:
            continue
        used_old.add(i)
        used_new.add(j)
        pairs.append((i, j))
    found: list[Finding] = []
    for i, j in sorted(pairs, key=lambda pair: pair[1]):
        before, after = old[i], new[j]
        if before.id != after.id:
            found.append(
                Finding(
                    rel,
                    "criterion-renumbered",
                    f"{before.id} is now {after.id} ({CRITERIA_FIELD} line {after.line}); "
                    "criterion IDs are never renumbered",
                )
            )
    return found


def _items(root: Path, stubs: bool = False) -> tuple[list[tuple[str, Item]], list[Finding]]:
    out: list[tuple[str, Item]] = []
    skipped: list[Finding] = []
    paths: list[Path] = []
    for top in ITEM_DIRS:
        base = root / top
        if base.is_dir():
            paths.extend(sorted(base.rglob("*.md")))
    for path in paths:
        rel = path.relative_to(root).as_posix()
        if any(rel.startswith(g + "/") for g in GENERATED_DIRS):
            continue
        item, _ = load_item(path, root)
        if item is None:
            skipped.append(Finding(rel, "unparsed", "not an item file; run backlog-sync check"))
            continue
        if item.is_stub and not stubs:
            continue  # stubs carry no text
        out.append((rel, item))
    return out, skipped


def readiness(root: Path, base_root: Path | None = None) -> list[Finding]:
    """Gap report for every full item under ``root``; never writes.

    With ``base_root``, criteria are also compared, by uid, with the same items there.
    A base file that does not parse cannot be compared, so it is reported as
    ``base/<path>: unparsed`` and the comparison never looks clean while incomplete,
    even when the candidate repairs that file.
    """
    items, findings = _items(root)
    base: dict[str, Item] = {}
    if base_root is not None:
        old_items, skipped = _items(base_root)
        findings.extend(
            Finding(
                f"base/{f.path}",
                f.rule,
                "not an item file in the base revision; criterion IDs not compared with it",
            )
            for f in skipped
        )
        for _, old in old_items:
            base.setdefault(old.uid, old)
    for rel, item in items:
        findings.extend(gaps(item, rel))
        if item.uid in base:
            findings.extend(renumbered(base[item.uid], item, rel))
    return sorted(findings, key=lambda f: f.path)  # stable: per-file order is kept


SRS_TYPE = "Requirement"
TEST_CASE_TYPE = "TestCase"
UNTESTED_RULE = "no-test-case"
UNTESTED_NOTE = (
    "a boundary link is stored on the open end and a test case may be withheld from the "
    "open tree, so this check is complete only on the combined trees: run it on the "
    "restricted tree with --open OPEN"
)


def is_ready(item: Item, rel: str) -> bool:
    """A full SRS is ready when its template (claimed, or the default) is a ``ready`` one
    and it has no gaps against it; the rule ``backlog-sync events`` replays."""
    if item.is_stub or item.type != SRS_TYPE:
        return False
    claim = item.meta.get("template")
    template = default_template(item.type) if claim is None else None
    if isinstance(claim, str):
        template = TEMPLATES.get(claim)
    return template is not None and template.maturity == "ready" and not gaps(item, rel)


def untested(root: Path, open_root: Path | None = None) -> list[Finding]:
    """Advice: every ready SRS under ``root`` that no TestCase tests.

    A test case covers an SRS when its file has ``tests`` naming the SRS, or when the SRS
    has ``tested_by`` naming it. A ``tested_by`` target counts when it is a TestCase in
    the trees read, full or stub, or is not in them at all (it may be withheld, or its
    file may not parse, which the gap report lists); a target of another type does not.
    A boundary link sits on the open end (backlog-sync.md "Typed edges"): a restricted SRS
    tested by an open test case is named only by ``tests`` in the open tree. With
    ``open_root`` (the open tree, when ``root`` is the restricted one) its links and
    types are read too, so the check is complete; only SRS under ``root`` are listed.
    """
    items, _ = _items(root, stubs=True)
    linked = list(items)
    if open_root is not None:
        linked.extend(_items(open_root, stubs=True)[0])
    type_of: dict[str, str] = {}
    covered: set[str] = set()
    for _, item in linked:
        if item.number and (item.number not in type_of or not item.is_stub):
            type_of[item.number] = item.type
        if item.type == TEST_CASE_TYPE:
            covered.update(
                link.target for link in item.links if link.kind == "tests" and not link.inverse
            )
    found: list[Finding] = []
    for rel, item in items:
        if not is_ready(item, rel) or item.number in covered:
            continue
        if any(
            link.kind == "tests"
            and link.inverse
            and type_of.get(link.target, TEST_CASE_TYPE) == TEST_CASE_TYPE
            for link in item.links
        ):
            continue
        found.append(Finding(rel, UNTESTED_RULE, "ready SRS that no TestCase tests (advice)"))
    return sorted(found, key=lambda f: f.path)
