"""Effective product spec: platform baseline plus product overrides (BS-007).

See docs/specs/backlog-sync.md, "Product composition". The effective spec of a product
at a version is the set of Requirements that product ships:

1. every platform Requirement whose ``applies_to`` admits the product and version,
2. minus each one an applicable overlay Requirement ``overrides``,
3. plus every applicable overlay Requirement (overrides, extensions and the product's
   own SRS alike),

with ``implements:`` checked against the platform contract it points at. Given the
platform at a later revision (``upstream``), it also lists the platform SRS that
changed under an override, extension or implementation since the pinned baseline.

Everything is read from directories; nothing here touches git or ADO.
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from workflow_automations.backlog_sync.check import load_tree
from workflow_automations.backlog_sync.model import Finding, Item

PRODUCT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
VERSION_RE = re.compile(r"^\d+(?:\.\d+)*$")
# One constraint: an operator and a dotted version, e.g. ``>= 5.3``.
CONSTRAINT_RE = re.compile(r"(>=|<=|==|!=|>|<)\s*([^\s<>=!]+)")
OPS = {
    ">=": lambda a, b: a >= b,
    "<=": lambda a, b: a <= b,
    ">": lambda a, b: a > b,
    "<": lambda a, b: a < b,
    "==": lambda a, b: a == b,
    "!=": lambda a, b: a != b,
}
COMPOSITION_KEYS = ("overrides", "extends", "implements")
# Keys whose change does not change what a requirement says: where it sits in the
# hierarchy. Every other front matter key and every field section counts.
HIERARCHY_KEYS = frozenset({"parent", "children"})
EFFECTIVE_COLUMNS = ("number", "uid", "tree", "path", "overrides", "extends", "implements")

Version = tuple[int, ...]


class ComposeError(ValueError):
    """Bad product name or version on the command line."""


def parse_version(text: str) -> Version:
    """A dotted numeric version; trailing zeros do not matter (5 == 5.0)."""
    if not VERSION_RE.match(text):
        raise ComposeError(f"version must be dotted numbers like 5.3, got {text!r}")
    parts = [int(p) for p in text.split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


@dataclass(frozen=True)
class Applicability:
    """Parsed ``applies_to``: product -> constraints that must all hold.

    ``None`` (no key) applies to every product and version.
    """

    products: dict[str, tuple[tuple[str, Version], ...]]

    def admits(self, product: str, version: Version) -> bool:
        if product not in self.products:
            return False
        return all(OPS[op](_pad(version, v), _pad(v, version)) for op, v in self.products[product])


def _pad(a: Version, b: Version) -> Version:
    return a + (0,) * max(0, len(b) - len(a))


def parse_applies_to(value: Any) -> tuple[Applicability | None, str | None]:
    """Parse an ``applies_to`` list; return (applicability, error message).

    Each entry is a product with optional constraints, ``os-a``, ``os-a >= 5.3`` or
    ``os-a >= 5 < 6``. An entry that starts with an operator continues the previous
    entry, so ``[os-a >= 5.0, < 6]`` is one range. A product may appear in one entry
    only: unions of ranges are not supported, so ``[os-a < 5, os-a >= 6]`` is an error
    rather than being read as either a union or an empty intersection.
    """
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return None, "`applies_to` must be a list of strings"
    if not value:
        return None, "`applies_to` is empty; omit the key to apply to every product"
    products: dict[str, list[tuple[str, Version]]] = {}
    current: str | None = None
    for entry in value:
        text = entry.strip()
        head = re.match(r"^([^\s<>=!]+)\s*(.*)$", text)
        if head and not CONSTRAINT_RE.match(text):
            name, rest = head.group(1), head.group(2)
            if not PRODUCT_RE.match(name):
                return None, f"`applies_to` entry {entry!r}: {name!r} is not a product name"
            if name in products:
                return None, (
                    f"`applies_to` names {name} twice; write one range per product, "
                    f"e.g. `{name} >= 5, < 6` (unions are not supported)"
                )
            products[name] = []
            current = name
        else:
            if current is None:
                return None, f"`applies_to` entry {entry!r} has no product to constrain"
            rest = text
        constraints, error = _constraints(rest, entry)
        if error:
            return None, error
        products[current].extend(constraints)
    return Applicability({p: tuple(c) for p, c in products.items()}), None


def _constraints(text: str, entry: str) -> tuple[list[tuple[str, Version]], str | None]:
    found: list[tuple[str, Version]] = []
    pos = 0
    text = text.strip()
    while pos < len(text):
        match = CONSTRAINT_RE.match(text, pos)
        if not match:
            return [], f"`applies_to` entry {entry!r}: cannot read {text[pos:]!r}"
        try:
            found.append((match.group(1), parse_version(match.group(2))))
        except ComposeError:
            return [], f"`applies_to` entry {entry!r}: {match.group(2)!r} is not a version"
        pos = match.end()
        while pos < len(text) and text[pos].isspace():
            pos += 1
    return found, None


@dataclass
class Source:
    """One loaded item and the tree it came from."""

    tree: str
    platform: bool
    item: Item


@dataclass
class Row:
    number: str
    uid: str
    tree: str
    path: str
    overrides: list[str] = field(default_factory=list)
    extends: list[str] = field(default_factory=list)
    implements: list[str] = field(default_factory=list)


@dataclass
class Result:
    rows: list[Row]
    findings: list[Finding]
    upstream: list[Finding]
    withheld: list[str]  # numbers of Requirements known only as stubs


@dataclass
class _Merged:
    """Several trees as one: full items by uid (a full file beats a stub) and stubs."""

    full: dict[str, Source] = field(default_factory=dict)
    stubs: dict[str, Source] = field(default_factory=dict)
    by_number: dict[str, Source] = field(default_factory=dict)
    findings: list[Finding] = field(default_factory=list)


def _named(prefix: str, roots: list[Path], platform: bool) -> list[tuple[str, Path, bool]]:
    """Name trees by role and order: ``platform``, ``platform-2``, ``overlay``..."""
    return [(prefix if i == 0 else f"{prefix}-{i + 1}", r, platform) for i, r in enumerate(roots)]


def _load(roots: list[tuple[str, Path, bool]]) -> _Merged:
    merged = _Merged()
    order = {name: i for i, (name, _, _) in enumerate(roots)}
    for name, root, platform in roots:
        tree = load_tree(root, name)
        loaded = {f"{name}/{item.rel}" for item in tree.items.values()}
        # Findings that kept a file out of this tree, or dropped one of its composition
        # references, change the effective set; check reports the rest.
        merged.findings.extend(
            f for f in tree.findings if f.path not in loaded or _drops_composition(f)
        )
        for item in tree.items.values():
            source = Source(name, platform, item)
            where = f"{name}/{item.rel}"
            if item.is_stub:
                if item.uid not in merged.stubs:
                    merged.stubs[item.uid] = source
                continue
            if item.uid in merged.full:
                other = merged.full[item.uid]
                merged.findings.append(
                    Finding(
                        where, "unique-uid", f"uid {item.uid} also in {other.tree}/{other.item.rel}"
                    )
                )
                continue
            merged.full[item.uid] = source
    for source in sorted(
        list(merged.full.values())
        + [s for uid, s in merged.stubs.items() if uid not in merged.full],
        key=lambda s: (order[s.tree], s.item.rel),  # platform trees first, as given
    ):
        number = source.item.number
        other = merged.by_number.get(number)
        if other is not None and other.item.uid != source.item.uid:
            merged.findings.append(
                Finding(
                    f"{source.tree}/{source.item.rel}",
                    "unique-number",
                    f"number {number} also in {other.tree}/{other.item.rel}",
                )
            )
            continue
        if other is None or (other.item.is_stub and not source.item.is_stub):
            merged.by_number[number] = source
    return merged


COMPOSITION_KEY_RE = re.compile(r"`(?:overrides|extends|implements)`")


def _drops_composition(finding: Finding) -> bool:
    """A file-level finding after which the loader kept the item but lost a reference.

    ``link-syntax`` on ``overrides: ["SRS-IPC-0412"]`` (no brackets) drops the whole key,
    and ``schema`` reports a composition key on a type that cannot carry it; either way
    the effective set would silently miss an override, extension or implementation.
    """
    return finding.rule in ("link-syntax", "schema") and bool(
        COMPOSITION_KEY_RE.search(finding.detail)
    )


def check_output_path(out: Path, roots: list[Path]) -> str | None:
    """Why ``out`` may not be written: it lies inside, or is a file of, an input tree.

    Paths are compared after resolving symlinks and ``..`` (an existing file or a new
    one), and an existing file with several hard links is compared by inode with every
    file of the trees, so no alias of an input file can be overwritten.
    """
    target = out.resolve()
    resolved = [root.resolve() for root in roots]
    for root, real in zip(roots, resolved, strict=True):
        if target == real or target.is_relative_to(real):
            return f"{out} is inside the input tree {root}; write the output elsewhere"
    try:
        stat = out.stat()
    except OSError:
        return None
    if stat.st_nlink > 1:
        key = (stat.st_dev, stat.st_ino)
        for root, real in zip(roots, resolved, strict=True):
            for path in real.rglob("*"):
                try:
                    other = path.stat()
                except OSError:
                    continue
                if (other.st_dev, other.st_ino) == key:
                    return f"{out} is a hard link to {path} in the input tree {root}"
    return None


def compose(
    platform: list[Path],
    overlays: list[Path],
    product: str,
    version: str,
    upstream: list[Path] | None = None,
) -> Result:
    """The effective Requirement set of ``product`` at ``version``."""
    if not PRODUCT_RE.match(product):
        raise ComposeError(f"product must be a name like os-a, got {product!r}")
    want = parse_version(version)
    merged = _load(_named("platform", platform, True) + _named("overlay", overlays, False))
    findings = list(merged.findings)

    def where(source: Source) -> str:
        return f"{source.tree}/{source.item.rel}"

    requirements = sorted(
        (s for s in merged.full.values() if s.item.type == "Requirement"),
        key=lambda s: (not s.platform, s.item.number),
    )
    applies: dict[str, bool] = {}
    for source in requirements:
        if "applies_to" not in source.item.meta:
            applies[source.item.uid] = True
            continue
        parsed, error = parse_applies_to(source.item.meta["applies_to"])
        if error:
            findings.append(Finding(where(source), "applies-to", error))
            applies[source.item.uid] = False
            continue
        applies[source.item.uid] = parsed.admits(product, want)

    label = f"{product} {version}"
    replaced: dict[str, Source] = {}  # platform uid -> applicable overlay that overrides it
    kept: dict[str, list[tuple[Source, str]]] = {}  # extends/implements targets
    rows: list[Row] = []
    links: list[tuple[Source, str, Source]] = []  # (from, key, resolved target)
    for source in requirements:
        item = source.item
        row = Row(item.number, item.uid, source.tree, item.rel)
        seen: set[tuple[str, str]] = set()
        for ref in item.refs:
            if ref.kind not in COMPOSITION_KEYS or (ref.kind, ref.target) in seen:
                continue
            seen.add((ref.kind, ref.target))
            key = ref.kind
            if key != "implements" and source.platform:
                findings.append(
                    Finding(
                        where(source),
                        "composition",
                        f"`{key}` belongs on a product SRS in an overlay, not on a platform SRS",
                    )
                )
                continue
            target = _target(merged, source, key, ref.target, findings)
            if target is None:
                continue
            getattr(row, key).append(target.item.number)
            if not applies[item.uid]:
                continue
            links.append((source, key, target))
            if not applies.get(target.item.uid, False):
                findings.append(
                    Finding(
                        where(source),
                        f"{_rule(key)}-inapplicable",
                        f"{key} {target.item.number}, which does not apply to {label}",
                    )
                )
            if key == "overrides":
                other = replaced.get(target.item.uid)
                if other is not None:
                    findings.append(
                        Finding(
                            where(source),
                            "override-conflict",
                            f"{target.item.number} is also overridden by {other.item.number} "
                            f"for {label}",
                        )
                    )
                else:
                    replaced[target.item.uid] = source
            else:
                kept.setdefault(target.item.uid, []).append((source, key))
        if applies[item.uid]:
            rows.append(row)
    for uid, sources in kept.items():
        if uid in replaced:
            for source, key in sources:
                findings.append(
                    Finding(
                        where(source),
                        f"{_rule(key)}-overridden",
                        f"{key} {merged.full[uid].item.number}, which "
                        f"{replaced[uid].item.number} overrides for {label}",
                    )
                )
    rows = [r for r in rows if r.uid not in replaced]
    rows.sort(key=lambda r: r.number)

    withheld = sorted(
        s.item.number
        for uid, s in merged.stubs.items()
        if uid not in merged.full and s.item.type == "Requirement"
    )
    upstream_findings: list[Finding] = []
    if upstream:
        later = _load(_named("upstream", upstream, True))
        findings.extend(later.findings)
        upstream_findings = _upstream_changes(links, later, where)
    return Result(rows, _dedupe(findings), upstream_findings, withheld)


def _rule(key: str) -> str:
    return {"overrides": "override", "extends": "extends", "implements": "implements"}[key]


def _target(
    merged: _Merged, source: Source, key: str, number: str, findings: list[Finding]
) -> Source | None:
    """Resolve one composition reference to a full platform Requirement, or report why not."""
    rule = f"{_rule(key)}-target"
    path = f"{source.tree}/{source.item.rel}"
    target = merged.by_number.get(number)
    if target is None:
        findings.append(Finding(path, rule, f"{key} {number}, which is in no platform tree"))
        return None
    if target.item.is_stub:
        findings.append(
            Finding(
                path,
                rule,
                f"{key} {number}, known only as a {target.item.stub} stub; pass the tree "
                "that holds its file with --platform",
            )
        )
        return None
    if not target.platform:
        findings.append(
            Finding(
                path,
                rule,
                f"{key} {number}, which is in {target.tree}, not in a platform tree",
            )
        )
        return None
    if target.item.type != "Requirement":
        findings.append(
            Finding(path, rule, f"{key} {number}, a {target.item.type}, not a Requirement")
        )
        return None
    if key == "implements" and target.item.meta.get("contract") is not True:
        findings.append(
            Finding(
                path,
                "implements-non-contract",
                f"implements {number}, which is not a contract SRS (no `contract: true`)",
            )
        )
        return None
    return target


def content(item: Item) -> dict[str, Any]:
    """What a Requirement says, for comparing two revisions of it.

    Field sections and every front matter key except the hierarchy (``parent``,
    ``children``). Link keys compare by target, so ``"[[X]]"`` and ``[[X]]`` match.
    """
    out: dict[str, Any] = {}
    link_keys = {ref.key for ref in item.links} | {ref.key for ref in item.refs}
    for key, value in item.meta.items():
        if key in HIERARCHY_KEYS:
            continue
        if key in link_keys:
            targets = [r.target for r in item.links + item.refs if r.key == key]
            out[f"key {key}"] = sorted(targets)
        else:
            out[f"key {key}"] = value
    for name, text in item.fields.items():
        out[f"field {name}"] = text
    return out


def _upstream_changes(links, later: _Merged, where) -> list[Finding]:
    found: list[Finding] = []
    for source, key, target in links:
        newer = later.full.get(target.item.uid)
        head = f"{key} {target.item.number}"
        if newer is None:
            stub = later.stubs.get(target.item.uid)
            detail = (
                f"{head}, known upstream only as a {stub.item.stub} stub"
                if stub is not None
                else f"{head}, which is gone upstream"
            )
            found.append(Finding(where(source), "upstream-removed", detail))
            continue
        old, new = content(target.item), content(newer.item)
        changed = sorted(k for k in set(old) | set(new) if old.get(k) != new.get(k))
        if changed:
            found.append(
                Finding(
                    where(source),
                    "upstream-changed",
                    f"{head}, changed upstream in {newer.tree}/{newer.item.rel}: "
                    + ", ".join(changed),
                )
            )
    return _dedupe(found)


def _dedupe(findings: list[Finding]) -> list[Finding]:
    return list(dict.fromkeys(findings))


def render_tsv(rows: list[Row]) -> str:
    out = io.StringIO()
    writer = csv.writer(out, delimiter="\t", lineterminator="\n")
    writer.writerow(EFFECTIVE_COLUMNS)
    for row in rows:
        writer.writerow(
            [
                row.number,
                row.uid,
                row.tree,
                row.path,
                ",".join(row.overrides),
                ",".join(row.extends),
                ",".join(row.implements),
            ]
        )
    return out.getvalue()
