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
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from workflow_automations.backlog_sync.model import Finding, Item, load_item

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
    findings = list(tree.findings)
    for item in tree.items.values():
        if item.is_stub:
            continue
        if item.tier is not None and item.tier != "open":
            findings.append(
                Finding(f"open/{item.rel}", "tier", "a full item in the open tree has `tier: open`")
            )
    graph = _Graph({uid: ("open", item) for uid, item in tree.items.items()})
    findings.extend(graph.findings)
    findings.extend(_graph_rules(graph))
    return findings


def check_combined(open_root: Path, restricted_root: Path, coverage: Path) -> list[Finding]:
    """Validate both trees as one graph, with the private coverage file."""
    open_tree = load_tree(open_root, "open")
    restricted = load_tree(restricted_root, "restricted")
    findings = list(open_tree.findings) + list(restricted.findings)

    for item in open_tree.items.values():
        if not item.is_stub and item.tier is not None and item.tier != "open":
            findings.append(
                Finding(f"open/{item.rel}", "tier", "a full item in the open tree has `tier: open`")
            )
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

    rows, coverage_findings = read_coverage(coverage)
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

    # Coverage: exactly one item row per uid, matching what the trees hold.
    expected: dict[str, tuple[str, str]] = {}
    for uid, (tree_name, item) in combined.items():
        expected[uid] = ("exported", f"{tree_name}/{item.rel}")
    for uid, item in open_tree.items.items():
        if item.stub == "mirror":
            expected[uid] = ("mirror", f"open/{item.rel}")
    for uid, (tree_name, item) in reference_stubs.items():
        expected[uid] = ("reference", f"{tree_name}/{item.rel}")
    for uid, (disposition, where) in sorted(expected.items()):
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
    for uid, got in sorted(item_rows.items()):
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

    # Every link and reference authored in the open tree must resolve in the open
    # namespace (open items and open stubs) before the overlay: an open file may not
    # rely on a private target that only the restricted tree supplies.
    open_numbers = {item.number for item in open_tree.items.values()}
    for item in open_tree.items.values():
        for ref in [*item.links, *item.refs]:
            if ref.target not in open_numbers:
                findings.append(
                    Finding(
                        f"open/{item.rel}",
                        "open-link",
                        f"`{ref.key}: [[{ref.target}]]` does not resolve in the open tree "
                        "(an open file reaches a restricted item only through a mirror stub)",
                    )
                )

    nodes: dict[str, tuple[str, Item]] = dict(combined)
    for uid, entry in reference_stubs.items():
        nodes.setdefault(uid, entry)
    graph = _Graph(nodes)
    findings.extend(graph.findings)
    findings.extend(_graph_rules(graph))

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
    return findings


def _edge_key(edge: Edge) -> str:
    return ":".join(edge)


def read_coverage(path: Path) -> tuple[dict[str, dict[str, list[str]]], list[Finding]]:
    """Read ``coverage.tsv``: columns record, key, disposition, detail.

    ``record`` is ``item`` (key = uid) or ``edge`` (key = ``kind:from-uid:to-uid``).
    Returns record -> key -> list of dispositions, so duplicates stay visible.
    """
    rows: dict[str, dict[str, list[str]]] = {"item": defaultdict(list), "edge": defaultdict(list)}
    findings: list[Finding] = []
    where = str(path)
    try:
        handle = path.open(encoding="utf-8", newline="")
    except OSError as exc:
        return rows, [Finding(where, "coverage", f"cannot read coverage file: {exc}")]
    with handle:
        reader = csv.reader(handle, delimiter="\t")
        header = next(reader, None)
        if header is None or tuple(header[: len(COVERAGE_COLUMNS)]) != COVERAGE_COLUMNS:
            return rows, [
                Finding(where, "coverage", f"header must start with {', '.join(COVERAGE_COLUMNS)}")
            ]
        for line, row in enumerate(reader, start=2):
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
            rows[record][key].append(disposition)
    return rows, findings


class _Graph:
    """Nodes (uid -> (tree, item)) and the edges their files carry, by identity."""

    def __init__(self, nodes: dict[str, tuple[str, Item]]) -> None:
        self.nodes = nodes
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
        for uid, (tree, item) in sorted(nodes.items()):
            where = f"{tree}/{item.rel}"
            for link in item.links:
                other = self.by_number.get(link.target)
                if other is None:
                    self.findings.append(
                        Finding(where, "link", f"`{link.key}: [[{link.target}]]` does not resolve")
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
            for ref in item.refs:
                if ref.target not in self.by_number:
                    self.findings.append(
                        Finding(
                            where, "reference", f"{ref.key} `[[{ref.target}]]` does not resolve"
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
