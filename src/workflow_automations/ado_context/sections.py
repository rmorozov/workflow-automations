"""ADO text fields to Markdown sections: text is moved, never rewritten.

A Bug's report or a Task's description is usually one field in which the reporter typed their
own labels ("Steps:", "Expected result:", "DoD:"). ``split_labels`` cuts the converted document
at those labels. A line counts as a label only when it starts with a known one followed by a
colon, or is nothing but that label. Text before the first label stays in the unlabelled part,
so nothing is lost and nothing is guessed.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping

from workflow_automations.ado_context.html import split_lines
from workflow_automations.backlog_sync.html_md import (
    Node,
    map_text,
    normalize,
    tree_to_markdown,
)

UNLABELLED = ""

# Bug section -> the labels that open it, as typed by people, compared without case.
LABELS: dict[str, tuple[str, ...]] = {
    "observed": (
        "actual",
        "actual result",
        "actual results",
        "actual behavior",
        "actual behaviour",
        "observed",
        "observed result",
        "observed behavior",
        "observed behaviour",
        "symptom",
        "symptoms",
    ),
    "expected": (
        "expected",
        "expected result",
        "expected results",
        "expected behavior",
        "expected behaviour",
    ),
    "reproduce": (
        "steps",
        "steps to reproduce",
        "repro steps",
        "reproduction steps",
        "how to reproduce",
    ),
    "environment": ("environment", "configuration", "precondition", "preconditions", "setup"),
    "evidence": ("evidence", "log", "logs", "trace", "backtrace", "stack trace"),
    "fix-on": ("fix needed on", "fix on", "target branch", "target branches"),
}
# The same for a Task.
TASK_LABELS: dict[str, tuple[str, ...]] = {
    "description": ("description",),
    "done": (
        "done when",
        "dod",
        "definition of done",
        "definition of done (dod)",
        "dod (definition of done)",
        "done criteria",
        "acceptance criteria",
    ),
}

_LABEL_LINE = re.compile(r"\s*([^:\uff1a\n]{1,40}?)\s*[:\uff1a]")


def _plain(nodes: list[Node]) -> str:
    out = []
    for node in nodes:
        if node[0] in ("text", "code"):
            out.append(node[1])
        elif node[0] == "br":
            out.append("\n")
        else:
            out.append(_plain(node[-1]))
    return "".join(out)


def _drop(nodes: list[Node], count: int) -> list[Node]:
    """``nodes`` without their first ``count`` characters of text."""
    out: list[Node] = []
    for node in nodes:
        if count <= 0:
            out.append(node)
            continue
        size = len(_plain([node]))
        if size <= count:
            count -= size
        elif node[0] in ("text", "code"):
            out.append((node[0], node[1][count:]))
            count = 0
        else:
            out.append((*node[:-1], _drop(node[-1], count)))
            count = 0
    return out


def label_index(labels: Mapping[str, tuple[str, ...]]) -> dict[str, str]:
    """Folded label -> section; one label cannot open two sections."""
    index: dict[str, str] = {}
    for section, names in labels.items():
        for name in names:
            folded = " ".join(name.split()).casefold()
            if index.setdefault(folded, section) != section:
                raise ValueError(f"label {name!r} opens both {index[folded]!r} and {section!r}")
    return index


def _has_link(nodes: list[Node], end: int) -> bool:
    """A link starts within the first ``end`` characters."""
    for node in nodes:
        if end <= 0:
            return False
        if node[0] == "link" or (node[0] in ("strong", "em") and _has_link(node[1], end)):
            return True
        end -= len(_plain([node]))
    return False


def _label(line: list[Node], index: Mapping[str, str]) -> tuple[str, list[Node]] | None:
    """``(section, rest of the line)`` when the line starts with a label.

    A label that is itself a link stays in the text, because its target is content.
    """
    text = _plain(line)
    whole = " ".join(text.split()).casefold()
    if whole in index:
        return index[whole], line if _has_link(line, len(text)) else []
    if match := _LABEL_LINE.match(text):
        folded = " ".join(match.group(1).split()).casefold()
        if folded in index:
            rest = line if _has_link(line, match.end()) else _drop(line, match.end())
            return index[folded], rest
    return None


def split_labels(tree: list[Node], index: Mapping[str, str]) -> dict[str, list[Node]]:
    """The document cut at its labels; ``UNLABELLED`` holds what precedes the first."""
    parts: dict[str, list[Node]] = {}
    current = UNLABELLED

    def add(block: Node) -> None:
        parts.setdefault(current, []).append(block)

    for block in tree:
        if block[0] == "h" and (hit := _label(block[2], index)):
            current = hit[0]
            parts.setdefault(current, [])
            if hit[1]:
                add(("p", hit[1]))
            continue
        if block[0] != "p":
            add(block)
            continue
        pending: list[Node] = []
        for line in split_lines(block[1]):
            hit = _label(line, index)
            if hit is None:
                pending += [("br",), *line] if pending else line
                continue
            if pending:
                add(("p", pending))
            current, pending = hit
            parts.setdefault(current, [])
        if pending:
            add(("p", pending))
    return {name: normalize(blocks) for name, blocks in parts.items()}


def render(tree: list[Node], transform: Callable[[str], str] | None = None) -> str:
    """Markdown of a section's document; its own headings go below the section's."""
    if transform is not None:
        tree = map_text(tree, transform)
    lowered = [("h", min(6, b[1] + 2), b[2]) if b[0] == "h" else b for b in tree]
    return tree_to_markdown(lowered)
