r"""``policy.yaml`` and alias tables for the classification gate (BS-003).

See docs/specs/backlog-sync.md "Classification gate". The policy is reviewed in Gerrit
like any other file and carries a ``version`` that every review decision is bound to.

```yaml
version: 7
scope:                       # an item outside any listed value is not exported
  projects: [Platform]       # System.TeamProject; omitted = any
  areas: ['Platform\IPC']   # area path prefixes; omitted = any
  types: [Requirement]       # ADO work item types; omitted = any spec type
fields:                      # source fields that may leave ADO
  - System.Title
  - System.Description
disclosure:
  field: Custom.Disclosure   # Open or Restricted; wins over the tags and the defaults
  tags:                      # System.Tags names, any case; omitted = tags are not read
    open: disclosure:open
    restricted: disclosure:restricted
  defaults:                  # longest matching area prefix wins
    - {area: 'Platform', tier: open}
    - {area: 'Platform\Closed', tier: restricted}
  fallback: restricted       # no field value, no tag and no matching default
edges:                       # tier-boundary edges to withhold
  withhold_kinds: [affects]
  withhold_areas: ['Platform\Sec']
scanner:
  hard:                      # infrastructure and secrets: held in both tiers, no override
    - {id: lab-url, pattern: 'https?://lab\.'}
  review:                    # held back for a person to decide
    - {id: codename, pattern: '\bbluebird\b', ignore_case: true}
aliases: [aliases/platform.yaml]   # alias tables, relative to this file
```

An alias table belongs to one group of disclosure stewards:

```yaml
table: platform-clients
version: 3
entries:
  - {name: Acme Corp, alias: client-a}
```

Built-in hard rules (private keys, credentials, IPv4 addresses) always run;
a policy can add to them but not switch them off.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from workflow_automations.backlog_sync.capture import SPEC_TYPES
from workflow_automations.backlog_sync.model import LINK_KINDS, DuplicateKeyError, _UniqueKeyLoader

TIERS = ("open", "restricted")
GATED_DEFAULT_FIELDS = (
    "System.Title",
    "System.Description",
    "Microsoft.VSTS.Common.AcceptanceCriteria",
    "Microsoft.VSTS.TCM.Steps",
    "Custom.LikeC4",
)
_ID = re.compile(r"^[a-z0-9][a-z0-9-]*$")


class PolicyError(ValueError):
    """The policy or an alias table cannot be used; nothing is gated with it."""


@dataclass(frozen=True)
class Rule:
    id: str
    pattern: re.Pattern[str]
    hard: bool

    def matches(self, text: str) -> list[str]:
        return [m.group(0) for m in self.pattern.finditer(text) if m.group(0)]


BUILTIN_HARD = (
    Rule("private-key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"), True),
    Rule(
        "credential",
        re.compile(
            # A name and a value with a digit; in JSON both are quoted, in a log the quotes escaped.
            r"(?i)(?:(?:password|passwd|(?<![a-z])(?:pwd(?=['\"\\\s]*[:=][\s'\"\\]*[^\s'\"\\/])"
            r"|api[_-]?key|secret[_-]?key|client[_-]?secret|account[_-]?key"
            r"|(?:secret|shared)[_-]?access[_-]?key"
            r"|(?:access|auth|refresh|private|session)[_-]?token))"
            r"(?:\\?['\"])?\s*[:=]\s*(?:\\?['\"])?|--password\s+)"
            # A value that is nothing but a placeholder doesn't count, in Markdown neither.
            r"(?!(?:\$\{[\w.{}\\]{0,100}\}|(?:\\?\*){3,}\w{0,4})[`.,;)\\\]}|]{0,3}(?:[\s'\"<]|$))"
            r"(?=[^\s'\"<]{0,200}\d)[^\s'\"<]{6,}"
            # These names have other uses: only one long word, and no address in a log.
            r"|(?<![a-z])(?<!page_)(?<!next_)(?:token|secret)(?:\\?['\"])?\s*[:=]\s*(?:\\?['\"])?"
            r"(?!0x|/)(?=[\w+/]{0,200}\d)[\w+/]{16,}={0,2}(?![\w+/=:(-]|\.\w)"
            r"|\bauthorization(?:\\?['\"])?\s*[:=]\s*(?:\\?['\"])?(?:basic|bearer)\s+"
            r"(?:(?=[\w.~+/=-]{0,200}\d)[\w.~+/=-]{8,}|[\w.~+/=-]{20,})"
            r"|\bbearer\s+(?=[\w+/=]{0,200}\d)[\w+/=]{20,}"
            # https://user:password@host, but no placeholder and no port before a later @
            r"|\b[a-z][a-z0-9+.-]{1,15}://[^\s/:@'\"<>?#]{0,100}:"
            r"(?!(?:pass(?:word|wd)?|x+)@)[^\s/@'\"<>{}$?#,*]{1,200}@"
            # Tokens that say what they are
            r"|\bgh[opsu]_\w{20,}|\bgithub_pat_\w{20,}|\bglpat-[\w-]{16,}|\bAKIA[0-9A-Z]{16}\b"
            r"|(?<![\w-])eyJ[\w-]{10,}\.eyJ[\w-]{10,}"
        ),
        True,
    ),
    Rule(
        "ipv4",
        re.compile(
            r"(?<![\w.])(?:(?:25[0-5]|2[0-4]\d|1?\d?\d)\.){3}(?:25[0-5]|2[0-4]\d|1?\d?\d)(?![\w.])"
        ),
        True,
    ),
)


@dataclass(frozen=True)
class AliasEntry:
    name: str
    alias: str


@dataclass(frozen=True)
class AliasTable:
    table: str
    version: str
    entries: tuple[AliasEntry, ...]
    path: Path


@dataclass
class Policy:
    version: str
    path: Path
    projects: tuple[str, ...] | None = None
    areas: tuple[str, ...] | None = None
    types: tuple[str, ...] | None = None
    fields: tuple[str, ...] = GATED_DEFAULT_FIELDS
    disclosure_field: str = "Custom.Disclosure"
    disclosure_tags: dict[str, str] | None = None  # tier -> tag name, case-folded
    defaults: tuple[tuple[str, str], ...] = ()
    fallback: str = "restricted"
    withhold_kinds: frozenset[str] = frozenset()
    withhold_areas: tuple[str, ...] = ()
    rules: tuple[Rule, ...] = BUILTIN_HARD
    tables: tuple[AliasTable, ...] = ()
    _alias_re: re.Pattern[str] | None = field(default=None, repr=False)
    _alias_of: dict[str, AliasEntry] = field(default_factory=dict, repr=False)

    # -- classification -----------------------------------------------------------------
    def in_scope(self, fields: dict[str, Any]) -> str | None:
        """None when in scope, otherwise why not."""
        kind = fields.get("System.WorkItemType")
        if self.types is not None and kind not in self.types:
            return f"type {kind!r} is outside the policy scope"
        project = fields.get("System.TeamProject")
        if self.projects is not None and project not in self.projects:
            return f"project {project!r} is outside the policy scope"
        area = fields.get("System.AreaPath")
        if self.areas is not None and not under(area, self.areas):
            return "area path is outside the policy scope"
        return None

    def default_tier(self, area: Any) -> str:
        best: tuple[int, str] | None = None
        for prefix, tier in self.defaults:
            if under(area, (prefix,)) and (best is None or len(prefix) > best[0]):
                best = (len(prefix), tier)
        return best[1] if best else self.fallback

    def tag_tiers(self, tags: Any) -> list[str]:
        """The tiers whose disclosure tag is among ``tags`` (``System.Tags``: names
        separated by ``;``), compared case-insensitively; empty when tags are not read."""
        if self.disclosure_tags is None or not isinstance(tags, str):
            return []
        present = {t.strip().casefold() for t in tags.split(";")}
        return [tier for tier in TIERS if self.disclosure_tags[tier] in present]

    def alias_versions(self) -> list[str]:
        return [f"{t.table}@{t.version}" for t in sorted(self.tables, key=lambda t: t.table)]

    # -- aliases ------------------------------------------------------------------------
    def alias_names(self, text: str) -> list[AliasEntry]:
        if self._alias_re is None:
            return []
        return [self._alias_of[_fold(m.group(0))] for m in self._alias_re.finditer(text)]

    def substitute(self, text: str) -> tuple[str, list[str]]:
        """Replace every alias-table name in ``text``; returns the aliases used."""
        if self._alias_re is None:
            return text, []
        used: list[str] = []

        def repl(match: re.Match[str]) -> str:
            entry = self._alias_of[_fold(match.group(0))]
            if entry.alias not in used:
                used.append(entry.alias)
            return entry.alias

        return self._alias_re.sub(repl, text), used


def _fold(name: str) -> str:
    return " ".join(name.split()).casefold()


def under(area: Any, prefixes: tuple[str, ...] | list[str]) -> bool:
    if not isinstance(area, str):
        return False
    return any(area == p or area.startswith(p.rstrip("\\") + "\\") for p in prefixes)


def _yaml(path: Path) -> Any:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise PolicyError(f"{path}: cannot read ({exc.strerror or exc})") from exc
    try:
        return yaml.load(text, Loader=_UniqueKeyLoader)  # noqa: S506 - SafeLoader subclass
    except DuplicateKeyError as exc:
        raise PolicyError(f"{path}: {exc}") from exc
    except yaml.YAMLError as exc:
        raise PolicyError(f"{path}: not valid YAML ({exc})") from exc


def _keys(where: str, data: Any, allowed: set[str], required: set[str] = frozenset()) -> dict:
    if not isinstance(data, dict):
        raise PolicyError(f"{where}: expected a mapping")
    unknown = sorted(set(data) - allowed, key=str)
    if unknown:
        raise PolicyError(f"{where}: unknown key(s) {', '.join(map(str, unknown))}")
    missing = sorted(required - set(data))
    if missing:
        raise PolicyError(f"{where}: missing key(s) {', '.join(missing)}")
    return data


def _strings(where: str, value: Any, allow_empty: bool = False) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(v, str) and v.strip() for v in value):
        raise PolicyError(f"{where}: expected a list of non-empty strings")
    if not value and not allow_empty:
        raise PolicyError(f"{where}: empty list; omit the key to allow any value")
    if len(set(value)) != len(value):
        raise PolicyError(f"{where}: repeated value")
    return tuple(value)


def _version(where: str, value: Any) -> str:
    if isinstance(value, bool) or not isinstance(value, (int, str)) or not str(value).strip():
        raise PolicyError(f"{where}: version must be a non-empty string or integer")
    return str(value).strip()


def _rules(where: str, value: Any, hard: bool, seen: set[str]) -> list[Rule]:
    if not isinstance(value, list):
        raise PolicyError(f"{where}: expected a list of rules")
    rules = []
    for i, raw in enumerate(value):
        spot = f"{where}[{i}]"
        data = _keys(spot, raw, {"id", "pattern", "ignore_case"}, {"id", "pattern"})
        rid, pattern = data["id"], data["pattern"]
        if not isinstance(rid, str) or not _ID.match(rid):
            raise PolicyError(f"{spot}: id must be lowercase letters, digits and '-'")
        if rid in seen:
            raise PolicyError(f"{spot}: rule id {rid!r} is used twice")
        seen.add(rid)
        if not isinstance(pattern, str) or not pattern:
            raise PolicyError(f"{spot}: pattern must be a non-empty string")
        flags = re.IGNORECASE if data.get("ignore_case") is True else 0
        if "ignore_case" in data and not isinstance(data["ignore_case"], bool):
            raise PolicyError(f"{spot}: ignore_case must be true or false")
        try:
            compiled = re.compile(pattern, flags)
        except re.error as exc:
            raise PolicyError(f"{spot}: bad pattern ({exc})") from exc
        if compiled.match(""):
            raise PolicyError(f"{spot}: pattern matches the empty string")
        rules.append(Rule(rid, compiled, hard))
    return rules


def load_alias_table(path: Path) -> AliasTable:
    data = _keys(
        str(path), _yaml(path), {"table", "version", "entries"}, {"table", "version", "entries"}
    )
    name = data["table"]
    if not isinstance(name, str) or not _ID.match(name):
        raise PolicyError(f"{path}: table must be lowercase letters, digits and '-'")
    if not isinstance(data["entries"], list):
        raise PolicyError(f"{path}: entries must be a list")
    entries = []
    for i, raw in enumerate(data["entries"]):
        spot = f"{path}: entries[{i}]"
        entry = _keys(spot, raw, {"name", "alias"}, {"name", "alias"})
        if not all(isinstance(entry[k], str) and entry[k].strip() for k in ("name", "alias")):
            raise PolicyError(f"{spot}: name and alias must be non-empty strings")
        if not _ID.match(entry["alias"]):
            raise PolicyError(f"{spot}: alias must be lowercase letters, digits and '-'")
        entries.append(AliasEntry(entry["name"].strip(), entry["alias"]))
    return AliasTable(name, _version(str(path), data["version"]), tuple(entries), path)


def _compile_aliases(
    tables: list[AliasTable],
) -> tuple[re.Pattern[str] | None, dict[str, AliasEntry]]:
    by_name: dict[str, tuple[AliasEntry, str]] = {}
    aliases: dict[str, str] = {}
    for table in tables:
        for entry in table.entries:
            folded = _fold(entry.name)
            if folded in by_name:
                other = by_name[folded][1]
                raise PolicyError(f"alias name {entry.name!r} is in {other} and {table.table}")
            owner = aliases.setdefault(entry.alias, folded)
            if owner != folded:
                raise PolicyError(f"alias {entry.alias!r} stands for two names")
            by_name[folded] = (entry, table.table)
    if not by_name:
        return None, {}
    for alias in aliases:
        if _fold(alias) in by_name:
            raise PolicyError(f"alias {alias!r} is itself an alias-table name")
    names = sorted(by_name, key=lambda n: (-len(n), n))  # longest first
    # Any run of whitespace (a space, a no-break space, a line break) separates words.
    pattern = "|".join(r"\s+".join(re.escape(w) for w in n.split(" ")) for n in names)
    compiled = re.compile(rf"(?<!\w)(?:{pattern})(?!\w)", re.IGNORECASE)
    return compiled, {n: e for n, (e, _) in by_name.items()}


def _disclosure_tags(raw: Any) -> dict[str, str]:
    tags = _keys("disclosure.tags", raw, set(TIERS), set(TIERS))
    out: dict[str, str] = {}
    for tier in TIERS:
        name = tags[tier]
        if not isinstance(name, str) or not name.strip():
            raise PolicyError(f"disclosure.tags.{tier}: expected a non-empty tag name")
        if ";" in name:
            raise PolicyError(f"disclosure.tags.{tier}: a tag name cannot contain ';'")
        out[tier] = name.strip().casefold()
    if out["open"] == out["restricted"]:
        raise PolicyError("disclosure.tags: open and restricted name the same tag")
    return out


def load_policy(path: Path) -> Policy:
    data = _keys(
        str(path),
        _yaml(path),
        {"version", "scope", "fields", "disclosure", "edges", "scanner", "aliases"},
        {"version"},
    )
    policy = Policy(version=_version(str(path), data["version"]), path=path)
    if "scope" in data:
        scope = _keys("scope", data["scope"], {"projects", "areas", "types"})
        if "projects" in scope:
            policy.projects = _strings("scope.projects", scope["projects"])
        if "areas" in scope:
            policy.areas = _strings("scope.areas", scope["areas"])
        if "types" in scope:
            policy.types = _strings("scope.types", scope["types"])
            unknown = [t for t in policy.types if t not in SPEC_TYPES]
            if unknown:
                raise PolicyError(f"scope.types: not a spec type: {', '.join(unknown)}")
    if "fields" in data:
        policy.fields = _strings("fields", data["fields"])
    if "disclosure" in data:
        disc = _keys("disclosure", data["disclosure"], {"field", "tags", "defaults", "fallback"})
        if "field" in disc:
            if not isinstance(disc["field"], str) or not disc["field"].strip():
                raise PolicyError("disclosure.field: expected a field reference name")
            policy.disclosure_field = disc["field"]
        if "tags" in disc:
            policy.disclosure_tags = _disclosure_tags(disc["tags"])
        if "fallback" in disc:
            if disc["fallback"] not in TIERS:
                raise PolicyError("disclosure.fallback: expected open or restricted")
            policy.fallback = disc["fallback"]
        defaults = []
        raw_defaults = disc.get("defaults", [])
        if not isinstance(raw_defaults, list):
            raise PolicyError("disclosure.defaults: expected a list")
        for i, raw in enumerate(raw_defaults):
            spot = f"disclosure.defaults[{i}]"
            entry = _keys(spot, raw, {"area", "tier"}, {"area", "tier"})
            if not isinstance(entry["area"], str) or not entry["area"].strip():
                raise PolicyError(f"{spot}: area must be a non-empty string")
            if entry["tier"] not in TIERS:
                raise PolicyError(f"{spot}: tier must be open or restricted")
            if any(entry["area"] == a for a, _ in defaults):
                raise PolicyError(f"{spot}: area {entry['area']!r} is listed twice")
            defaults.append((entry["area"], entry["tier"]))
        policy.defaults = tuple(defaults)
    if "edges" in data:
        edges = _keys("edges", data["edges"], {"withhold_kinds", "withhold_areas"})
        if "withhold_kinds" in edges:
            kinds = _strings("edges.withhold_kinds", edges["withhold_kinds"])
            unknown = [k for k in kinds if k not in LINK_KINDS]
            if unknown:
                raise PolicyError(f"edges.withhold_kinds: unknown kind(s) {', '.join(unknown)}")
            policy.withhold_kinds = frozenset(kinds)
        if "withhold_areas" in edges:
            policy.withhold_areas = _strings("edges.withhold_areas", edges["withhold_areas"])
    seen = {r.id for r in BUILTIN_HARD}
    rules = list(BUILTIN_HARD)
    if "scanner" in data:
        scanner = _keys("scanner", data["scanner"], {"hard", "review"})
        rules += _rules("scanner.hard", scanner.get("hard", []), True, seen)
        rules += _rules("scanner.review", scanner.get("review", []), False, seen)
    policy.rules = tuple(rules)
    if "aliases" in data:
        tables = []
        for rel in _strings("aliases", data["aliases"]):
            tables.append(load_alias_table(path.parent / rel))
        names = [t.table for t in tables]
        if len(set(names)) != len(names):
            raise PolicyError("aliases: two files declare the same table")
        policy.tables = tuple(tables)
        policy._alias_re, policy._alias_of = _compile_aliases(tables)
    return policy


__all__ = [
    "AliasEntry",
    "AliasTable",
    "BUILTIN_HARD",
    "Policy",
    "PolicyError",
    "Rule",
    "load_alias_table",
    "load_policy",
    "under",
]
