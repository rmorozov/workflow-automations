"""Item files of the backlog-sync system model: parsing, schema and typed edges.

An item file is markdown with YAML front matter (see docs/specs/backlog-sync.md,
"Item files"). This module turns one file into an :class:`Item` plus a list of
:class:`Finding` for everything that is wrong with the file on its own. Checks that
need the whole tree (uniqueness, link resolution, cardinality, cycles, coverage) live
in :mod:`workflow_automations.backlog_sync.check`.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

TYPES = ("Epic", "Feature", "UserStory", "Requirement", "TestCase")
TIERS = ("open", "restricted", "withheld")
STUB_KINDS = {"mirror": "restricted", "reference": "withheld"}
STUB_KEYS = frozenset({"uid", "number", "type", "stub", "tier"})

# Canonical link kinds: key on the canonical end, and the inverse key used when the
# edge sits on the other end. ``single`` keys hold one link, the others a list.
LINK_KINDS: dict[str, tuple[str, str]] = {
    # kind: (canonical key, inverse key)
    "parent": ("parent", "children"),
    "depends_on": ("depends_on", "required_by"),
    "blocked_by": ("blocked_by", "blocks"),
    "affects": ("affects", "affected_by"),
    "tests": ("tests", "tested_by"),
    "duplicate_of": ("duplicate_of", "duplicated_by"),
    "related": ("related", "related"),
}
SINGLE_LINK_KEYS = frozenset({"parent"})
LINK_KEYS: dict[str, tuple[str, bool]] = {}  # key -> (kind, inverse?)
for _kind, (_canonical, _inverse) in LINK_KINDS.items():
    LINK_KEYS[_canonical] = (_kind, False)
    LINK_KEYS.setdefault(_inverse, (_kind, True))

COMMON_KEYS = frozenset({"uid", "number", "type", "tier", "title", "template", "applies_to"})
TYPE_KEYS: dict[str, frozenset[str]] = {
    "Epic": frozenset(),
    "Feature": frozenset({"likec4"}),
    "UserStory": frozenset({"view"}),
    "Requirement": frozenset(
        {"allocated_to", "contract", "idl", "overrides", "extends", "implements"}
    ),
    "TestCase": frozenset(),
}
FIELDS: dict[str, frozenset[str]] = {
    "Epic": frozenset({"Description"}),
    "Feature": frozenset({"Description", "AcceptanceCriteria"}),
    "UserStory": frozenset({"Description", "AcceptanceCriteria"}),
    "Requirement": frozenset({"Description", "AcceptanceCriteria"}),
    "TestCase": frozenset({"Description", "Steps"}),
}

NUMBER_RE = re.compile(r"^[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+$")
PROVISIONAL_PREFIX = "NEW-"
LINK_RE = re.compile(r"^\[\[([^\[\]]+)\]\]$")
TEXT_REF_RE = re.compile(r"\[\[([^\[\]\n]+)\]\]")
UID_TEXT = r"[0-9a-f]{8}-[0-9a-f]{4}-7[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}"
# A field mention names a readable number or a provisional NEW-<full uid>; anything
# else in double brackets (``[[nodiscard]]``, ``[[fallthrough]]``) is ordinary text.
MENTION_RE = re.compile(rf"^(?:{NUMBER_RE.pattern[1:-1]}|{PROVISIONAL_PREFIX}{UID_TEXT})$")
FENCE_RE = re.compile(r"^ {0,3}(`{3,}(?=[^`]*$)|~{3,})")  # a ``` info string has no backtick
CLOSING_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})[ \t]*$")  # CommonMark 4.5: no suffix
# An inline code span may wrap lines within a paragraph, never across a blank line.
CODE_SPAN_RE = re.compile(r"(`+)(?!`)(?:(?!\n[ \t]*\n).)+?(?<!`)\1(?!`)", re.DOTALL)
REFERENCE_KEYS = ("overrides", "extends", "implements")


class DuplicateKeyError(yaml.YAMLError):
    """A mapping repeats a key; safe_load would silently keep the last value."""


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that rejects repeated keys and reads date-like scalars as strings.

    Implicit timestamps are off: ``title: 2026-02-30`` is a title, not a date that the
    timestamp constructor would reject with a ValueError.
    """

    def construct_mapping(self, node, deep=False):  # type: ignore[override]
        seen: dict[Any, int] = {}
        for key_node, _ in node.value:
            key = self.construct_object(key_node, deep=deep)
            try:
                hash(key)
            except TypeError:
                continue  # SafeLoader reports unhashable keys itself
            line = key_node.start_mark.line + 1
            if key in seen:
                raise DuplicateKeyError(
                    f"key `{key}` appears twice (front matter lines {seen[key]} and {line})"
                )
            seen[key] = line
        return super().construct_mapping(node, deep=deep)


_UniqueKeyLoader.yaml_implicit_resolvers = {
    first: [(tag, regexp) for tag, regexp in resolvers if tag != "tag:yaml.org,2002:timestamp"]
    for first, resolvers in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


MARKER_RE = re.compile(r"^<!-- field: ([A-Za-z]+) -->$")
MARKER_LIKE_RE = re.compile(r"^\s*<!--\s*field\b")


@dataclass(frozen=True)
class Finding:
    """One rule violation, reported as ``path: rule: detail``."""

    path: str
    rule: str
    detail: str

    def __str__(self) -> str:
        return f"{self.path}: {self.rule}: {self.detail}"


@dataclass(frozen=True)
class LinkRef:
    """A link as written in one file: the key it was found under and its target number."""

    key: str
    kind: str
    inverse: bool
    target: str


@dataclass
class Item:
    """One parsed item file. ``rel`` is the POSIX path relative to the tree root."""

    rel: str
    uid: str
    number: str
    type: str
    tier: str | None
    stub: str | None
    meta: dict[str, Any]
    links: list[LinkRef] = field(default_factory=list)
    fields: dict[str, str] = field(default_factory=dict)

    refs: list[LinkRef] = field(default_factory=list)

    @property
    def is_stub(self) -> bool:
        return self.stub is not None


def split_front_matter(text: str) -> tuple[str, str] | None:
    """Return (yaml text, body) when ``text`` starts with a ``---`` front matter block."""
    lines = text.splitlines(keepends=True)
    if not lines or lines[0].rstrip("\r\n") != "---":
        return None
    for i in range(1, len(lines)):
        if lines[i].rstrip("\r\n") == "---":
            return "".join(lines[1:i]), "".join(lines[i + 1 :])
    return None


def _link_target(value: Any) -> str | None:
    """Number named by one link value.

    Accepted: ``"[[N]]"`` (quoted), ``["N"]`` (an entry of the flow list ``[[N], [M]]``)
    and ``[["N"]]`` (a block-sequence entry ``- [[N]]``, which YAML reads as a list
    holding a list).
    """
    if isinstance(value, str):
        match = LINK_RE.match(value.strip())
        return match.group(1).strip() if match else None
    if isinstance(value, list) and len(value) == 1:
        inner = value[0]
        if isinstance(inner, list) and len(inner) == 1:
            inner = inner[0]
        if isinstance(inner, str) and inner.strip() and "[" not in inner:
            return inner.strip()
    return None


def parse_links(key: str, value: Any) -> tuple[list[str], str | None]:
    """Targets under one link key, or an error message."""
    if key in SINGLE_LINK_KEYS:
        # Unquoted ``parent: [[N]]`` parses as [["N"]]; quoted as "[[N]]".
        nested = isinstance(value, list) and len(value) == 1 and isinstance(value[0], list)
        values = [value[0]] if nested else [value]
    else:
        if not isinstance(value, list):
            return [], f"`{key}` must be a list of [[number]] links"
        values = value
    targets = []
    for entry in values:
        target = _link_target(entry)
        if target is None:
            return [], f"`{key}` has a value that is not a [[number]] link: {entry!r}"
        targets.append(target)
    return targets, None


def parse_fields(body: str) -> tuple[dict[str, str], list[str]]:
    """Split the body into field sections; return (fields, error messages).

    A field is absent when its marker is missing and empty when the marker has nothing
    after it. Non-blank text before the first marker belongs to no field and is an
    error, as is a line that looks like a marker but is malformed. A field line that
    would read as a marker is written with a leading backslash and unescaped here.
    """
    fields: dict[str, list[str]] = {}
    errors: list[str] = []
    current: str | None = None
    for number, line in enumerate(body.splitlines(), start=1):
        match = MARKER_RE.match(line)
        if match:
            name = match.group(1)
            if name in fields:
                errors.append(f"field `{name}` appears twice (body line {number})")
            fields[name] = []
            current = name
            continue
        if MARKER_LIKE_RE.match(line):
            errors.append(f"malformed field marker on body line {number}: {line.strip()!r}")
            current = ""  # text after a broken marker is reported once, by the marker
            fields.setdefault("", [])
            continue
        if current is None:
            if line.strip():
                errors.append(f"text outside any field section on body line {number}")
            continue
        if line.startswith("\\") and MARKER_LIKE_RE.match(line[1:]):
            line = line[1:]
        fields[current].append(line)
    fields.pop("", None)
    return {name: "\n".join(lines).strip("\n") for name, lines in fields.items()}, errors


def valid_uid(value: Any) -> bool:
    """A UUIDv7 in canonical lowercase form."""
    if not isinstance(value, str):
        return False
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return False
    return str(parsed) == value and parsed.version == 7  # canonical lowercase only


def valid_number(value: Any, uid: str | None = None) -> bool:
    """A readable number, or the provisional ``NEW-<full uid>`` of the item itself."""
    if not isinstance(value, str):
        return False
    if value.startswith(PROVISIONAL_PREFIX):
        return uid is not None and value == PROVISIONAL_PREFIX + uid
    return bool(NUMBER_RE.match(value))


def load_item(path: Path, root: Path) -> tuple[Item | None, list[Finding]]:
    """Parse one item file; return the item (None when unusable) and its own findings."""
    rel = PurePosixPath(path.relative_to(root)).as_posix()
    found: list[Finding] = []

    def bad(rule: str, detail: str) -> None:
        found.append(Finding(rel, rule, detail))

    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        bad("unreadable", str(exc))
        return None, found
    parts = split_front_matter(text)
    if parts is None:
        bad("front-matter", "file does not start with a --- front matter block")
        return None, found
    raw, body = parts
    try:
        meta = yaml.load(raw, Loader=_UniqueKeyLoader)  # noqa: S506 - SafeLoader subclass
    except DuplicateKeyError as exc:
        bad("duplicate-key", str(exc))
        return None, found
    except yaml.YAMLError as exc:
        bad("front-matter", f"invalid YAML: {exc}".splitlines()[0])
        return None, found
    except (ValueError, TypeError, OverflowError) as exc:
        # A constructor rejected a scalar, e.g. an explicit ``!!timestamp 2026-02-30``.
        bad("front-matter", f"invalid YAML value: {exc}".splitlines()[0])
        return None, found
    if not isinstance(meta, dict):
        bad("front-matter", "front matter is not a mapping")
        return None, found
    odd_keys = [k for k in meta if not isinstance(k, str)]
    if odd_keys:
        bad("schema", f"front matter keys must be strings, got {odd_keys!r}")
        return None, found

    uid = meta.get("uid")
    if not valid_uid(uid):
        bad("uid", f"`uid` must be a lowercase UUIDv7, got {uid!r}")
        return None, found
    number = meta.get("number")
    if not valid_number(number, uid):
        detail = (
            f"provisional number must be NEW-{uid}"
            if isinstance(number, str) and number.startswith(PROVISIONAL_PREFIX)
            else f"`number` is not a readable number like SRS-IPC-0412: {number!r}"
        )
        bad("number", detail)
        return None, found
    item_type = meta.get("type")
    if item_type not in TYPES:
        bad("type", f"`type` must be one of {', '.join(TYPES)}, got {item_type!r}")
        return None, found
    tier = meta.get("tier")
    if tier is None:
        bad("tier", "`tier` is missing")
    elif tier not in TIERS:
        bad("tier", f"`tier` must be one of {', '.join(TIERS)}, got {tier!r}")

    if "stub" in meta:
        return _load_stub(rel, meta, body, uid, number, item_type, tier, found)

    if tier == "withheld":
        bad("tier", "`tier: withheld` is valid only on a reference stub")
    allowed = COMMON_KEYS | TYPE_KEYS[item_type] | set(LINK_KEYS)
    for key in sorted(set(meta) - allowed):
        bad("schema", f"key `{key}` is not allowed on a {item_type}")
    title = meta.get("title")
    if not isinstance(title, str) or not title.strip():
        bad("schema", "`title` is missing or empty")
    for key in ("applies_to", "allocated_to", "likec4", "idl"):
        if key in meta and not _string_list(meta[key]):
            bad("schema", f"`{key}` must be a list of strings")
    if "contract" in meta and not isinstance(meta["contract"], bool):
        bad("schema", "`contract` must be true or false")
    for key in ("view", "template"):
        if key in meta and not isinstance(meta[key], str):
            bad("schema", f"`{key}` must be a string")

    links: list[LinkRef] = []
    for key, (kind, inverse) in LINK_KEYS.items():
        if key not in meta:
            continue
        targets, error = parse_links(key, meta[key])
        if error:
            bad("link-syntax", error)
            continue
        links.extend(LinkRef(key, kind, inverse, target) for target in targets)

    # References that must resolve but are not ADO links: composition keys and
    # [[number]] mentions in field text. They never become coverage edges.
    refs: list[LinkRef] = []
    for key in REFERENCE_KEYS:
        if key not in meta:
            continue
        targets, error = parse_links(key, meta[key])
        if error:
            bad("link-syntax", error)
            continue
        refs.extend(LinkRef(key, key, False, target) for target in targets)

    fields, errors = parse_fields(body)
    for message in errors:
        bad("field-marker", message)
    for name in sorted(set(fields) - FIELDS[item_type]):
        bad("field-marker", f"field `{name}` is not a field of a {item_type}")
    for name, text in sorted(fields.items()):
        for target in field_mentions(text):
            refs.append(LinkRef(f"field {name}", "mention", False, target))
    item = Item(rel, uid, number, item_type, tier, None, meta, links, fields, refs)
    return item, found


def field_mentions(text: str) -> list[str]:
    """Item handles mentioned as ``[[N]]`` in field text, outside code.

    Only readable numbers and ``NEW-<full uid>`` count. Text inside inline code spans
    and fenced code blocks is a literal example and is never a mention, so
    ``[[SRS-IPC-0001]]`` written in backticks is quoted, not linked.
    """
    targets: list[str] = []
    prose: list[str] = []
    fence: str | None = None
    for line in text.splitlines():
        if fence is not None:
            closer = CLOSING_FENCE_RE.match(line)
            if closer and closer.group(1)[0] == fence[0] and len(closer.group(1)) >= len(fence):
                fence = None
            continue
        opener = FENCE_RE.match(line)
        if opener:
            fence = opener.group(1)
            prose.append("")  # a fence ends the paragraph around it
            continue
        prose.append(line)
    for match in TEXT_REF_RE.finditer(CODE_SPAN_RE.sub("", "\n".join(prose))):
        target = match.group(1).strip()
        if MENTION_RE.match(target):
            targets.append(target)
    return targets


def _string_list(value: Any) -> bool:
    return isinstance(value, list) and all(isinstance(v, str) for v in value)


def _load_stub(
    rel: str,
    meta: dict[str, Any],
    body: str,
    uid: str,
    number: str,
    item_type: str,
    tier: Any,
    found: list[Finding],
) -> tuple[Item | None, list[Finding]]:
    stub = meta.get("stub")
    if not isinstance(stub, str) or stub not in STUB_KINDS:
        found.append(Finding(rel, "stub", f"`stub` must be mirror or reference, got {stub!r}"))
        return None, found
    expected_tier = STUB_KINDS[stub]
    if tier is not None and tier != expected_tier:
        found.append(
            Finding(rel, "stub", f"a {stub} stub must have `tier: {expected_tier}`, got {tier!r}")
        )
    for key in sorted(set(meta) - STUB_KEYS):
        found.append(Finding(rel, "stub", f"a stub carries no `{key}` (stubs have no payload)"))
    if body.strip():
        found.append(Finding(rel, "stub", "a stub has no body text"))
    expected_path = f"spec/stubs/{uid}.md"
    if rel != expected_path:
        found.append(Finding(rel, "layout", f"a stub must live at {expected_path}"))
    return Item(rel, uid, number, item_type, expected_tier, stub, meta), found
