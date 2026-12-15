"""Offline validation of item trees: ``backlog-sync check``.

Two modes, from docs/specs/backlog-sync.md "Item files":

* ``check_open(OPEN)`` validates the open tree alone; links from open items resolve to
  open items or stubs.
* ``check_combined(OPEN, RESTRICTED, COVERAGE)`` overlays the restricted tree: each
  mirror stub is replaced by the restricted item with the same uid, each reference stub
  is matched to its coverage disposition, and the whole graph is checked.

Edges are rebuilt by identity ``(kind, from uid, to uid)`` from canonical and inverse
keys alike, so the same edge written under ``depends_on`` on one end or
``required_by`` on the other is the same edge, and writing it on both ends is an error.
"""

from __future__ import annotations

import csv
import io
import re
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from workflow_automations.backlog_sync.model import (
    LINK_KINDS,
    Finding,
    Item,
    load_item,
    valid_uid,
)

ITEM_DIRS = ("spec", "test-cases")
GENERATED_DIRS = ("spec/elements",)

# Allowed parent types per child type, and whether a parent is required.
PARENTS: dict[str, tuple[frozenset[str], bool]] = {
    "Epic": (frozenset({"Epic"}), False),
    "Feature": (frozenset({"Epic"}), False),
    "UserStory": (frozenset({"Feature"}), True),
    "Requirement": (frozenset({"Feature", "UserStory"}), True),
    "TestCase": (frozenset(), False),
}
ITEM_DISPOSITIONS = frozenset(
    {"exported", "mirror", "reference", "execution", "excluded", "unresolved"}
)
EDGE_DESTINATIONS = frozenset({"written", "execution", "withheld", "excluded", "unresolved"})
COVERAGE_COLUMNS = ("record", "key", "disposition", "detail")
EXECUTION_KIND_RE = re.compile(r"^[a-z][a-z0-9_]*$")

Edge = tuple[str, str, str]  # (kind, from uid, to uid)


@dataclass
class Tree:
    """Items of one tree, keyed by uid, with the file of each written edge."""

    name: str
    items: dict[str, Item]
    findings: list[Finding]


def load_tree(root: Path, name: str) -> Tree:
    """Parse every item file under ``spec/`` and ``test-cases/`` of ``root``."""
    findings: list[Finding] = []
    items: dict[str, Item] = {}
    seen_numbers: dict[str, str] = {}
    paths: list[Path] = []
    for top in ITEM_DIRS:
        base = root / top
        if base.is_dir():
            paths.extend(sorted(base.rglob("*.md")))
    for path in paths:
        rel = path.relative_to(root).as_posix()
        if any(rel.startswith(g + "/") for g in GENERATED_DIRS):
            continue
        item, found = load_item(path, root)
        findings.extend(_prefix(name, found))
        if item is None:
            continue
        if item.uid in items:
            findings.append(
                Finding(
                    f"{name}/{rel}", "unique-uid", f"uid {item.uid} also in {items[item.uid].rel}"
                )
            )
            continue
        if item.number in seen_numbers:
            findings.append(
                Finding(
                    f"{name}/{rel}",
                    "unique-number",
                    f"number {item.number} also in {seen_numbers[item.number]}",
                )
            )
            continue
        items[item.uid] = item
        seen_numbers[item.number] = rel
    return Tree(name, items, findings)


def _prefix(name: str, findings: Iterable[Finding]) -> list[Finding]:
    return [Finding(f"{name}/{f.path}", f.rule, f.detail) for f in findings]


def check_open(open_root: Path) -> list[Finding]:
    """Validate the open tree alone."""
    tree = load_tree(open_root, "open")
    return list(tree.findings) + _open_rules(tree)


def _open_rules(tree: Tree, missing_rule: str = "link") -> list[Finding]:
    """Tier and whole-graph rules of the open tree on its own (items and open stubs)."""
    findings: list[Finding] = []
    for item in tree.items.values():
        if item.is_stub:
            continue
        if item.tier is not None and item.tier != "open":
            findings.append(
                Finding(f"open/{item.rel}", "tier", "a full item in the open tree has `tier: open`")
            )
    graph = _Graph({uid: ("open", item) for uid, item in tree.items.items()}, missing_rule)
    findings.extend(graph.findings)
    findings.extend(_graph_rules(graph))
    return findings


def _unique(findings: Iterable[Finding]) -> list[Finding]:
    """Drop repeats (a rule both graphs report), keeping first-seen order."""
    return list(dict.fromkeys(findings))


def check_combined(open_root: Path, restricted_root: Path, coverage: Path) -> list[Finding]:
    """Validate both trees as one graph, with the private coverage file."""
    open_tree = load_tree(open_root, "open")
    restricted = load_tree(restricted_root, "restricted")
    findings = list(open_tree.findings) + list(restricted.findings)

    # The open tree must pass on its own first: a clean combined result implies a clean
    # standalone open result for the same files. Its unresolved links and references are
    # reported as `open-link`: an open file may not rely on a private target that only
    # the restricted tree supplies, and the overlay may not supply an open item's parent.
    findings.extend(_open_rules(open_tree, missing_rule="open-link"))

    for item in restricted.items.values():
        if item.stub == "mirror":
            findings.append(
                Finding(
                    f"restricted/{item.rel}",
                    "stub",
                    "the restricted tree holds no mirror stubs; open items are read from the "
                    "open tree",
                )
            )
        elif not item.is_stub and item.tier is not None and item.tier != "restricted":
            findings.append(
                Finding(
                    f"restricted/{item.rel}",
                    "tier",
                    "a full item in the restricted tree has `tier: restricted`",
                )
            )

    rows, coverage_findings, coverage_complete = read_coverage(coverage)
    findings.extend(coverage_findings)
    item_rows = rows["item"]

    combined: dict[str, tuple[str, Item]] = {}
    for uid, item in open_tree.items.items():
        if not item.is_stub:
            combined[uid] = ("open", item)
    for uid, item in restricted.items.items():
        if item.is_stub:
            continue
        if uid in combined:
            findings.append(
                Finding(
                    f"restricted/{item.rel}",
                    "unique-uid",
                    f"uid {uid} is a full item in both trees ({combined[uid][1].rel})",
                )
            )
            continue
        combined[uid] = ("restricted", item)

    # Stubs: mirror -> restricted file; reference -> coverage disposition, no file.
    reference_stubs: dict[str, tuple[str, Item]] = {}
    for tree in (open_tree, restricted):
        for uid, item in tree.items.items():
            if not item.is_stub:
                continue
            where = f"{tree.name}/{item.rel}"
            if item.stub == "mirror":
                target = restricted.items.get(uid)
                if target is None or target.is_stub:
                    findings.append(
                        Finding(where, "mirror", "mirror stub has no restricted file with its uid")
                    )
                    continue
                if (target.number, target.type) != (item.number, item.type):
                    findings.append(
                        Finding(
                            where,
                            "mirror",
                            f"stub says {item.number} {item.type}, restricted file says "
                            f"{target.number} {target.type}",
                        )
                    )
            else:
                if uid in combined:
                    findings.append(
                        Finding(
                            where,
                            "reference",
                            "reference stub for an item that a tree holds "
                            f"({combined[uid][1].rel})",
                        )
                    )
                    continue
                previous = reference_stubs.get(uid)
                if previous and (previous[1].number, previous[1].type) != (item.number, item.type):
                    findings.append(
                        Finding(where, "reference", "reference stubs for one uid disagree")
                    )
                reference_stubs.setdefault(uid, (tree.name, item))

    # Coverage: exactly one item row per uid, matching what the trees hold. A coverage
    # file that could not be read in full is not compared: a partial parse would turn
    # every unread row into a spurious "no coverage row" finding.
    expected: dict[str, tuple[str, str]] = {}
    for uid, (tree_name, item) in combined.items():
        expected[uid] = ("exported", f"{tree_name}/{item.rel}")
    for uid, item in open_tree.items.items():
        if item.stub == "mirror":
            expected[uid] = ("mirror", f"open/{item.rel}")
    for uid, (tree_name, item) in reference_stubs.items():
        expected[uid] = ("reference", f"{tree_name}/{item.rel}")
    for uid, (disposition, where) in sorted(expected.items() if coverage_complete else ()):
        got = item_rows.get(uid, [])
        if len(got) == 0:
            findings.append(
                Finding(
                    where, "coverage", f"no coverage row for uid {uid} (expected {disposition})"
                )
            )
        elif len(got) > 1:
            findings.append(
                Finding(where, "coverage", f"{len(got)} coverage rows for uid {uid}; expected one")
            )
        elif got[0] != disposition:
            findings.append(
                Finding(
                    where,
                    "coverage",
                    f"coverage says {got[0]} for uid {uid}, expected {disposition}",
                )
            )
    for uid, got in sorted(item_rows.items() if coverage_complete else ()):
        if uid in expected:
            continue
        bad = [d for d in got if d in ("exported", "mirror", "reference")]
        if bad or len(got) > 1:
            findings.append(
                Finding(
                    str(coverage),
                    "coverage",
                    f"uid {uid} has rows {', '.join(got)} but no matching file in either tree",
                )
            )

    nodes: dict[str, tuple[str, Item]] = dict(combined)
    for uid, entry in reference_stubs.items():
        nodes.setdefault(uid, entry)
    graph = _Graph(nodes)
    findings.extend(graph.findings)
    findings.extend(_graph_rules(graph))
    findings.extend(_boundary(graph))
    if not coverage_complete:
        return _unique(findings)

    written = {key for key, dests in rows["edge"].items() if dests == ["written"]}
    for key, dests in sorted(rows["edge"].items()):
        if len(dests) > 1:
            findings.append(
                Finding(
                    str(coverage), "coverage", f"edge {key} has {len(dests)} rows; expected one"
                )
            )
    on_disk = {_edge_key(edge) for edge in graph.edges}
    for key in sorted(on_disk - written):
        findings.append(
            Finding(
                graph.edge_file(key),
                "coverage",
                f"edge {key} is on disk but not `written` in coverage",
            )
        )
    for key in sorted(written - on_disk):
        findings.append(
            Finding(
                str(coverage), "coverage", f"edge {key} is `written` in coverage but not on disk"
            )
        )
    return _unique(findings)


def _boundary(graph: _Graph) -> list[Finding]:
    """An edge between full items of different tiers is written on the open endpoint."""
    findings: list[Finding] = []
    for edge in sorted(graph.edges):
        kind, a, b = edge
        (tree_a, item_a), (tree_b, item_b) = graph.nodes[a], graph.nodes[b]
        if item_a.is_stub or item_b.is_stub or tree_a == tree_b:
            continue
        key = _edge_key(edge)
        if graph.writers.get(key) != "open":
            other = item_a if tree_a == "open" else item_b
            findings.append(
                Finding(
                    graph.edge_file(key),
                    "boundary",
                    f"{kind} edge with the open item {other.number} crosses tiers; write it on "
                    f"the open item {other.number}, through a mirror stub",
                )
            )
    return findings


def _edge_key(edge: Edge) -> str:
    return ":".join(edge)


def read_coverage(
    path: Path,
) -> tuple[dict[str, dict[str, list[str]]], list[Finding], bool]:
    """Read ``coverage.tsv``: columns record, key, disposition, detail.

    ``record`` is ``item`` (key = canonical uid) or ``edge`` (key =
    ``kind:from-uid:to-uid``; kind is a link kind, or any lowercase name for an
    ``execution`` edge). Returns record -> key -> list of dispositions, so duplicates stay
    visible, the findings, and whether the whole file was read. A file that cannot be
    read, decoded or parsed in full yields a finding and ``complete=False``.
    """
    rows: dict[str, dict[str, list[str]]] = {"item": defaultdict(list), "edge": defaultdict(list)}
    edge_lines: list[tuple[int, str, str]] = []
    findings: list[Finding] = []
    where = str(path)
    try:
        data = path.read_bytes()
    except OSError as exc:
        return rows, [Finding(where, "coverage", f"cannot read coverage file: {exc}")], False
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as exc:
        line = data[: exc.start].count(b"\n") + 1
        return rows, [Finding(f"{where}:{line}", "coverage", f"not UTF-8: {exc.reason}")], False
    reader = csv.reader(io.StringIO(text, newline=""), delimiter="\t", strict=True)
    try:
        header = next(reader, None)
        if header is None or tuple(header[: len(COVERAGE_COLUMNS)]) != COVERAGE_COLUMNS:
            message = f"header must start with {', '.join(COVERAGE_COLUMNS)}"
            return rows, [Finding(f"{where}:1", "coverage", message)], False
        for row in reader:
            line = reader.line_num
            if not row or not any(cell.strip() for cell in row):
                continue
            if len(row) < 3:
                findings.append(
                    Finding(f"{where}:{line}", "coverage", "row has fewer than 3 columns")
                )
                continue
            record, key, disposition = row[0].strip(), row[1].strip(), row[2].strip()
            allowed = {"item": ITEM_DISPOSITIONS, "edge": EDGE_DESTINATIONS}.get(record)
            if allowed is None:
                findings.append(
                    Finding(f"{where}:{line}", "coverage", f"unknown record {record!r}")
                )
                continue
            if disposition not in allowed:
                findings.append(
                    Finding(
                        f"{where}:{line}",
                        "coverage",
                        f"unknown {record} disposition {disposition!r}",
                    )
                )
                continue
            problem = _coverage_key_problem(record, key, disposition)
            if problem:
                findings.append(Finding(f"{where}:{line}", "coverage", problem))
                continue
            if record == "edge":
                key = _canonical_edge_key(key)
                edge_lines.append((line, key, disposition))
            rows[record][key].append(disposition)
    except csv.Error as exc:
        findings.append(Finding(f"{where}:{reader.line_num}", "coverage", f"malformed TSV: {exc}"))
        return rows, findings, False
    findings.extend(_edge_endpoint_problems(where, rows["item"], edge_lines))
    return rows, findings, True


def _canonical_edge_key(key: str) -> str:
    """``related`` is symmetric: its endpoints are stored in sorted order, as on disk."""
    kind, a, b = key.split(":")
    if kind == "related" and b < a:
        a, b = b, a
    return f"{kind}:{a}:{b}"


def _edge_endpoint_problems(
    where: str, items: dict[str, list[str]], edge_lines: list[tuple[int, str, str]]
) -> list[Finding]:
    """Check edge rows against the complete item index, so row order does not matter.

    Every endpoint of a reconciled edge is a reached item with its own item row. An
    `execution` edge has an `execution` item at one end; a `written` or `withheld` edge
    has none (an edge to a Task or Bug is routed to the execution view).
    """
    findings: list[Finding] = []
    for line, key, destination in edge_lines:
        _, a, b = key.split(":")
        missing = [end for end in (a, b) if end not in items]
        if missing:
            findings.append(
                Finding(
                    f"{where}:{line}",
                    "coverage",
                    f"edge {key} has no item row for {', '.join(missing)}",
                )
            )
            continue
        execution_ends = [end for end in (a, b) if "execution" in items[end]]
        if destination == "execution" and not execution_ends:
            findings.append(
                Finding(
                    f"{where}:{line}",
                    "coverage",
                    f"execution edge {key} has no `execution` item at either end",
                )
            )
        elif destination in ("written", "withheld") and execution_ends:
            findings.append(
                Finding(
                    f"{where}:{line}",
                    "coverage",
                    f"{destination} edge {key} reaches the execution item "
                    f"{execution_ends[0]}; route it as `execution`",
                )
            )
    return findings


def _coverage_key_problem(record: str, key: str, disposition: str) -> str | None:
    """Why a coverage key is malformed, or None."""
    if record == "item":
        if not valid_uid(key):
            return f"item key must be a lowercase UUIDv7, got {key!r}"
        return None
    parts = key.split(":")
    if len(parts) != 3:
        return f"edge key must be kind:from-uid:to-uid, got {key!r}"
    kind, a, b = parts
    if disposition == "execution":
        if not EXECUTION_KIND_RE.match(kind):
            return f"execution edge kind must be a lowercase name, got {kind!r}"
    elif kind not in LINK_KINDS:
        return f"edge kind must be one of {', '.join(LINK_KINDS)}, got {kind!r}"
    bad = [end for end in (a, b) if not valid_uid(end)]
    if bad:
        return f"edge endpoints must be lowercase UUIDv7, got {', '.join(map(repr, bad))}"
    if a == b:
        return "edge endpoints are the same uid"
    return None


class _Graph:
    """Nodes (uid -> (tree, item)) and the edges their files carry, by identity."""

    def __init__(self, nodes: dict[str, tuple[str, Item]], missing_rule: str = "link") -> None:
        self.nodes = nodes
        self.writers: dict[str, str] = {}  # edge key -> tree whose file holds it
        self.by_number: dict[str, str] = {}
        self.edges: set[Edge] = set()
        self.files: dict[str, str] = {}
        self.findings: list[Finding] = []
        for uid, (tree, item) in sorted(nodes.items()):
            other = self.by_number.setdefault(item.number, uid)
            if other != uid:
                first_tree, first = nodes[other]
                self.findings.append(
                    Finding(
                        f"{tree}/{item.rel}",
                        "unique-number",
                        f"number {item.number} also in {first_tree}/{first.rel}",
                    )
                )
        suffix = (
            " in the open tree (an open file reaches a restricted item only through a mirror stub)"
            if missing_rule == "open-link"
            else ""
        )
        for uid, (tree, item) in sorted(nodes.items()):
            where = f"{tree}/{item.rel}"
            for link in item.links:
                other = self.by_number.get(link.target)
                if other is None:
                    self.findings.append(
                        Finding(
                            where,
                            missing_rule,
                            f"`{link.key}: [[{link.target}]]` does not resolve{suffix}",
                        )
                    )
                    continue
                if other == uid:
                    self.findings.append(
                        Finding(where, "link", f"`{link.key}` links the item to itself")
                    )
                    continue
                if link.kind == "related":
                    edge = ("related", *sorted((uid, other)))
                elif link.inverse:
                    edge = (link.kind, other, uid)
                else:
                    edge = (link.kind, uid, other)
                key = _edge_key(edge)
                if edge in self.edges:
                    self.findings.append(
                        Finding(
                            where,
                            "edge-twice",
                            f"{link.kind} edge with {link.target} is also written in "
                            f"{self.files[key]}; store each edge once",
                        )
                    )
                    continue
                self.edges.add(edge)
                self.files[key] = where
                self.writers[key] = tree
            for ref in item.refs:
                if ref.target not in self.by_number:
                    rule = "reference" if missing_rule == "link" else missing_rule
                    self.findings.append(
                        Finding(
                            where, rule, f"{ref.key} `[[{ref.target}]]` does not resolve{suffix}"
                        )
                    )

    def edge_file(self, key: str) -> str:
        return self.files.get(key, "?")


def _graph_rules(graph: _Graph) -> list[Finding]:
    """Parent cardinality, layout, and cycles in hierarchy and dependencies."""
    findings: list[Finding] = []
    parents: dict[str, list[str]] = defaultdict(list)
    waits: dict[str, set[str]] = defaultdict(set)
    for kind, child, target in sorted(graph.edges):
        if kind == "tests" and graph.nodes[child][1].type != "TestCase":
            tree, item = graph.nodes[child]
            findings.append(
                Finding(
                    graph.edge_file(_edge_key((kind, child, target))),
                    "tests",
                    f"a tests edge starts at a TestCase, not the {item.type} {item.number}",
                )
            )
        if kind == "parent":
            parents[child].append(target)
        elif kind == "depends_on":
            waits[child].add(target)
        elif kind == "blocked_by":
            waits[child].add(target)

    for uid, (tree, item) in sorted(graph.nodes.items()):
        if item.is_stub:
            continue
        where = f"{tree}/{item.rel}"
        allowed, required = PARENTS[item.type]
        mine = parents.get(uid, [])
        if len(mine) > 1:
            numbers = ", ".join(sorted(graph.nodes[p][1].number for p in mine))
            findings.append(
                Finding(where, "parent", f"a {item.type} has one parent, found {numbers}")
            )
        elif not mine and required:
            kinds = " or ".join(sorted(allowed))
            findings.append(Finding(where, "parent", f"a {item.type} needs a {kinds} parent"))
        for parent in mine:
            parent_type = graph.nodes[parent][1].type
            if parent_type not in allowed:
                findings.append(
                    Finding(
                        where,
                        "parent",
                        f"a {item.type} cannot have a {parent_type} parent "
                        f"({graph.nodes[parent][1].number})",
                    )
                )
        findings.extend(_layout(where, item, [graph.nodes[p][1] for p in mine]))

    findings.extend(_cycles(graph, parents, "parent-cycle", "hierarchy"))
    findings.extend(_cycles(graph, waits, "dependency-cycle", "dependency"))
    return findings


def _layout(where: str, item: Item, parents: list[Item]) -> list[Finding]:
    """Paths depend only on numbers (spec: Layout)."""
    rel = item.rel
    expected: str | None = None
    if item.type == "Feature":
        expected = f"spec/features/{item.number}/feature.md"
    elif item.type == "UserStory":
        expected = f"spec/scenarios/{item.number}/story.md"
    elif item.type == "Epic":
        expected = f"spec/epics/{item.number}.md"
    if expected is not None:
        if rel != expected:
            return [Finding(where, "layout", f"a {item.type} lives at {expected}")]
        return []
    name = rel.rsplit("/", 1)[-1]
    if not (name == f"{item.number}.md" or name.startswith(f"{item.number}-")):
        return [Finding(where, "layout", f"file name must start with its number {item.number}")]
    if item.type == "TestCase":
        if not rel.startswith("test-cases/"):
            return [Finding(where, "layout", "a TestCase lives under test-cases/")]
        return []
    if item.type == "Requirement" and len(parents) == 1:
        parent = parents[0]
        folder = "features" if parent.type == "Feature" else "scenarios"
        expected_dir = f"spec/{folder}/{parent.number}/"
        if not rel.startswith(expected_dir) or "/" in rel[len(expected_dir) :]:
            return [
                Finding(where, "layout", f"a Requirement lives beside its parent in {expected_dir}")
            ]
    return []


def _cycles(
    graph: _Graph, succ: dict[str, list[str]] | dict[str, set[str]], rule: str, label: str
) -> list[Finding]:
    """One finding per cycle found by an iterative depth-first search."""
    findings: list[Finding] = []
    state: dict[str, int] = {}  # 1 = on stack, 2 = done
    for start in sorted(graph.nodes):
        if state.get(start):
            continue
        stack: list[tuple[str, list[str]]] = [(start, sorted(succ.get(start, ())))]
        path = [start]
        state[start] = 1
        while stack:
            node, pending = stack[-1]
            if not pending:
                stack.pop()
                path.pop()
                state[node] = 2
                continue
            nxt = pending.pop(0)
            if state.get(nxt) == 1:
                cycle = path[path.index(nxt) :] + [nxt]
                numbers = " -> ".join(graph.nodes[u][1].number for u in cycle)
                tree, item = graph.nodes[nxt]
                findings.append(Finding(f"{tree}/{item.rel}", rule, f"{label} cycle {numbers}"))
            elif not state.get(nxt):
                state[nxt] = 1
                path.append(nxt)
                stack.append((nxt, sorted(succ.get(nxt, ()))))
    return findings
