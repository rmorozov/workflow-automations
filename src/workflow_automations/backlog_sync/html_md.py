"""ADO HTML fields to markdown field sections, with an honest fidelity status.

The converter supports a small, round-trippable subset: paragraphs (``p``, ``div``),
headings, ordered and unordered lists (nested), preformatted blocks, and inline bold,
italic, code, links and line breaks. Everything else (tables, colours and other styling,
images, unknown tags or attributes) is rendered as text as well as it can be and marks
the field ``lossy``.

A field is ``exact`` only when it used nothing outside the subset **and** the markdown
written parses back to the same document tree: the claim is checked, not assumed.
``redacted`` (aliases or redactions applied) is set by the classification gate, never
here.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from html.parser import HTMLParser
from typing import Any

# Document tree. Blocks: ("p", inlines) ("h", level, inlines) ("list", ordered, items)
# ("pre", text) ("table", rows). Inlines: ("text", s) ("strong", inl) ("em", inl)
# ("code", s) ("link", href, inl) ("br",).
Node = tuple

BLOCK_TAGS = {"p", "div"}
HEADINGS = {f"h{n}": n for n in range(1, 7)}
INLINE_MAP = {"strong": "strong", "b": "strong", "em": "em", "i": "em"}
TRANSPARENT = {"span", "html", "body", "tbody", "thead"}  # no meaning of their own
SAFE_HREF = re.compile(r"^[^\s()<>\\]+$")


@dataclass
class Converted:
    markdown: str
    fidelity: str  # exact or lossy
    source_sha256: str
    published_sha256: str
    reasons: list[str] = field(default_factory=list)


def plain_view(markdown: str) -> str:
    """Rendered markdown with its backslash escapes removed: the text a reader sees."""
    return re.sub(r"\\(.)", r"\1", markdown)


def sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class _Builder(HTMLParser):
    """HTML to the document tree; records every construct outside the subset."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.blocks: list[Node] = []
        self.lossy: list[str] = []
        self.inline_stack: list[list] = [[]]  # open inline containers
        self.inline_tags: list[tuple[str, str | None]] = []  # (kind, href)
        self.lists: list[tuple[bool, list[list[Node]]]] = []  # open lists
        self.item_blocks: list[list[Node]] = []  # blocks of open list items
        self.heading: int | None = None
        self.pre: list[str] | None = None
        self.pre_links: list[str] = []  # targets of links open inside <pre>
        self.table: list[list[str]] | None = None
        self.cell: list[str] | None = None

    # -- helpers ---------------------------------------------------------------------
    def _target_blocks(self) -> list[Node]:
        return self.item_blocks[-1] if self.item_blocks else self.blocks

    def _flush_paragraph(self) -> None:
        if len(self.inline_stack) != 1:
            return  # inside an inline element: keep collecting
        inlines = self.inline_stack[0]
        self.inline_stack[0] = []
        if self.heading is not None:
            return
        if inlines:
            self._target_blocks().append(("p", inlines))

    def _note(self, reason: str) -> None:
        if reason not in self.lossy:
            self.lossy.append(reason)

    # -- parser callbacks ------------------------------------------------------------
    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        names = {name for name, _ in attrs}
        if self.pre is not None:
            self._pre_start(tag, attrs)
            return
        if self.table is not None:
            if tag in ("td", "th"):
                self.cell = []
                if names & {"colspan", "rowspan"}:
                    self._note("merged table cells")
            elif tag == "tr":
                self.table.append([])
            elif tag == "br" and self.cell is not None:
                self.cell.append(" ")
            return
        if tag == "a":
            href = dict(attrs).get("href") or ""
            if names - {"href"}:
                self._note("link attributes")
            if not SAFE_HREF.match(href):
                self._note("link target")
                href = ""
            self.inline_tags.append(("link", href))
            self.inline_stack.append([])
            return
        if names - {"dir"}:
            self._note(f"<{tag}> attributes")
        if tag in BLOCK_TAGS:
            self._flush_paragraph()
        elif tag in HEADINGS:
            self._flush_paragraph()
            self.heading = HEADINGS[tag]
        elif tag in ("ul", "ol"):
            self._flush_paragraph()
            self.lists.append((tag == "ol", []))
        elif tag == "li":
            self._flush_paragraph()
            if not self.lists:
                self._note("list item outside a list")
                self.lists.append((False, []))
            self.item_blocks.append([])
            self.lists[-1][1].append(self.item_blocks[-1])
        elif tag == "pre":
            self._flush_paragraph()
            self.pre = []
        elif tag == "table":
            self._flush_paragraph()
            self._note("table")
            self.table = []
        elif tag in INLINE_MAP:
            self.inline_tags.append((INLINE_MAP[tag], None))
            self.inline_stack.append([])
        elif tag == "code":
            self.inline_tags.append(("code", None))
            self.inline_stack.append([])
        elif tag == "br":
            self.inline_stack[-1].append(("br",))
        elif tag in TRANSPARENT:
            pass
        else:
            self._note(f"<{tag}>")

    def _pre_start(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        """Markup inside <pre>: only line breaks and bare code/span carry over as is."""
        values = dict(attrs)
        if tag == "br":
            self.pre.append("\n")
        elif tag in ("code", *TRANSPARENT):
            if set(values) - {"dir"}:
                self._note(f"<{tag}> attributes in preformatted text")
        elif tag == "img":
            self._note("image in preformatted text")
            alt = values.get("alt") or values.get("src") or ""
            self.pre.append(f"[image: {alt}]" if alt else "[image]")
        elif tag == "a":
            self._note("link in preformatted text")
            self.pre_links.append(values.get("href") or "")
        else:
            self._note(f"<{tag}> in preformatted text")

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        self.handle_starttag(tag, attrs)
        if tag not in ("br",):
            self.handle_endtag(tag)

    def handle_endtag(self, tag: str) -> None:
        if self.pre is not None:
            if tag == "a" and self.pre_links:
                href = self.pre_links.pop()
                if href:
                    self.pre.append(f" <{href}>")  # keep the target as visible text
            if tag == "pre":
                text = "".join(self.pre).strip("\n")
                self.pre = None
                self._target_blocks().append(("pre", text))
            return
        if self.table is not None:
            if tag in ("td", "th") and self.cell is not None:
                if not self.table:
                    self.table.append([])
                self.table[-1].append(" ".join("".join(self.cell).split()))
                self.cell = None
            elif tag == "table":
                rows = [row for row in self.table if row]
                self.table = None
                self._target_blocks().append(("table", rows))
            return
        if tag in INLINE_MAP or tag in ("code", "a"):
            if not self.inline_tags:
                return
            kind, href = self.inline_tags.pop()
            children = self.inline_stack.pop()
            if kind == "code":
                if any(c[0] != "text" for c in children):
                    self._note("markup inside code")
                text = "".join(c[1] if c[0] == "text" else " " for c in children)
                self.inline_stack[-1].append(("code", text))
            elif kind == "link" and not href:
                self.inline_stack[-1].extend(children)  # unusable target: keep the text
            elif kind == "link":
                self.inline_stack[-1].append(("link", href, children))
            else:
                self.inline_stack[-1].append((kind, children))
        elif tag in BLOCK_TAGS:
            self._flush_paragraph()
        elif tag in HEADINGS:
            if len(self.inline_stack) == 1:
                inlines = self.inline_stack[0]
                self.inline_stack[0] = []
                level = self.heading or HEADINGS[tag]
                self.heading = None
                self._target_blocks().append(("h", level, inlines))
        elif tag == "li":
            self._flush_paragraph()
            if self.item_blocks:
                self.item_blocks.pop()
        elif tag in ("ul", "ol"):
            self._flush_paragraph()
            if self.lists:
                ordered, items = self.lists.pop()
                self._target_blocks().append(("list", ordered, items))

    def handle_data(self, data: str) -> None:
        if self.pre is not None:
            self.pre.append(data)
        elif self.table is not None:
            if self.cell is not None:
                self.cell.append(data)
        else:
            self.inline_stack[-1].append(("text", data))

    def close_all(self) -> list[Node]:
        self.close()
        while len(self.inline_stack) > 1:
            self.handle_endtag("a" if self.inline_tags[-1][0] == "link" else "code")
        if self.pre is not None:
            self.handle_endtag("pre")
        if self.table is not None:
            self.handle_endtag("table")
        while self.lists:
            self.handle_endtag("ul")
        self._flush_paragraph()
        return self.blocks


def _normal_inlines(nodes: list[Node]) -> list[Node]:
    """Collapse whitespace, merge text, move edge spaces out of emphasis, drop empties."""
    out: list[Node] = []
    for node in nodes:
        if node[0] == "text":
            text = re.sub(r"\s+", " ", node[1])
            if out and out[-1][0] == "text":
                out[-1] = ("text", out[-1][1] + text)
            elif text:
                out.append(("text", text))
        elif node[0] in ("strong", "em", "link"):
            inner = _normal_inlines(list(node[-1]))
            lead = bool(inner) and inner[0][0] == "text" and inner[0][1].startswith(" ")
            trail = bool(inner) and inner[-1][0] == "text" and inner[-1][1].endswith(" ")
            inner = _strip(inner)
            if lead:
                out.append(("text", " "))
            if inner:
                out.append((*node[:-1], inner))
            if trail:
                out.append(("text", " "))
        elif node[0] == "code":
            if node[1]:
                out.append(node)
        else:
            out.append(node)
    merged: list[Node] = []
    for node in out:
        if node[0] == "text" and merged and merged[-1][0] == "text":
            merged[-1] = ("text", re.sub(r" +", " ", merged[-1][1] + node[1]))
        else:
            merged.append(node)
    return merged


def _strip(nodes: list[Node]) -> list[Node]:
    nodes = list(nodes)
    while nodes and nodes[0][0] == "br":
        nodes.pop(0)
    while nodes and nodes[-1][0] == "br":
        nodes.pop()
    if nodes and nodes[0][0] == "text":
        nodes[0] = ("text", nodes[0][1].lstrip(" "))
        if not nodes[0][1]:
            nodes.pop(0)
    if nodes and nodes[-1][0] == "text":
        nodes[-1] = ("text", nodes[-1][1].rstrip(" "))
        if not nodes[-1][1]:
            nodes.pop()
    # spaces around a line break are not content
    for i, node in enumerate(nodes):
        if node[0] == "br":
            if i > 0 and nodes[i - 1][0] == "text":
                nodes[i - 1] = ("text", nodes[i - 1][1].rstrip(" "))
            if i + 1 < len(nodes) and nodes[i + 1][0] == "text":
                nodes[i + 1] = ("text", nodes[i + 1][1].lstrip(" "))
    return [n for n in nodes if not (n[0] == "text" and not n[1])]


def normalize(blocks: list[Node]) -> list[Node]:
    out: list[Node] = []
    for block in blocks:
        if block[0] == "p":
            inlines = _strip(_normal_inlines(block[1]))
            if inlines:
                out.append(("p", inlines))
        elif block[0] == "h":
            out.append(("h", block[1], _strip(_normal_inlines(block[2]))))
        elif block[0] == "list":
            items = [normalize(item) for item in block[2]]
            out.append(("list", block[1], [item for item in items]))
        elif block[0] == "pre":
            out.append(block)
        elif block[0] == "table":
            out.append(block)
    return out


def html_to_tree(html: str) -> tuple[list[Node], list[str]]:
    builder = _Builder()
    builder.feed(html)
    blocks = builder.close_all()
    return normalize(blocks), builder.lossy


# --- markdown rendering -----------------------------------------------------------------

_ESCAPE = re.compile(r"([\\`*_\[\]<>])")
_LINE_START = re.compile(r"^(#|>|\+|-|=)")
_ORDERED_START = re.compile(r"^(\d+)([.)])")


def _text(s: str) -> str:
    return _ESCAPE.sub(r"\\\1", s)


def _cell(s: str) -> str:
    return _text(s).replace("|", "\\|")


def _code(s: str) -> str:
    longest = max((len(m) for m in re.findall(r"`+", s)), default=0)
    fence = "`" * (longest + 1)
    edge = s.startswith("`") or s.endswith("`") or (s.startswith(" ") and s.endswith(" "))
    pad = " " if edge else ""
    return f"{fence}{pad}{s}{pad}{fence}"


def _inline(nodes: list[Node]) -> str:
    parts: list[str] = []
    for node in nodes:
        kind = node[0]
        if kind == "text":
            parts.append(_text(node[1]))
        elif kind == "strong":
            parts.append(f"**{_inline(node[1])}**")
        elif kind == "em":
            parts.append(f"*{_inline(node[1])}*")
        elif kind == "code":
            parts.append(_code(node[1]))
        elif kind == "link":
            parts.append(f"[{_inline(node[2])}]({node[1]})")
        elif kind == "br":
            parts.append("\\\n")
    return "".join(parts)


def _escape_line_starts(text: str) -> str:
    out = []
    for line in text.split("\n"):
        if _LINE_START.match(line):
            line = "\\" + line
        elif m := _ORDERED_START.match(line):
            line = m.group(1) + "\\" + line[len(m.group(1)) :]
        out.append(line)
    return "\n".join(out)


def _render_blocks(blocks: list[Node]) -> list[str]:
    rendered: list[str] = []
    for block in blocks:
        kind = block[0]
        if kind == "p":
            rendered.append(_escape_line_starts(_inline(block[1])))
        elif kind == "h":
            rendered.append("#" * block[1] + " " + _inline(block[2]))
        elif kind == "pre":
            longest = max((len(m) for m in re.findall(r"^`{3,}", block[1], re.M)), default=2)
            fence = "`" * (longest + 1)
            rendered.append(f"{fence}\n{block[1]}\n{fence}")
        elif kind == "list":
            lines: list[str] = []
            for n, item in enumerate(block[2], start=1):
                marker = f"{n}. " if block[1] else "- "
                body = "\n".join(_render_blocks(item))
                first, *rest = body.split("\n") if body else [""]
                lines.append(marker + first)
                lines.extend((" " * len(marker) + line) if line else "" for line in rest)
            rendered.append("\n".join(lines))
        elif kind == "table":
            rows = block[1]
            if rows:
                width = max(len(row) for row in rows)
                cells = [row + [""] * (width - len(row)) for row in rows]
                out = ["| " + " | ".join(_cell(c) for c in cells[0]) + " |"]
                out.append("|" + "---|" * width)
                out += ["| " + " | ".join(_cell(c) for c in row) + " |" for row in cells[1:]]
                rendered.append("\n".join(out))
    return rendered


def tree_to_markdown(blocks: list[Node]) -> str:
    out: list[str] = []
    for i, text in enumerate(_render_blocks(blocks)):
        if i and blocks[i - 1][0] == "list" and blocks[i][0] == "list":
            out.append("<!-- -->")  # keep two adjacent lists apart
        out.append(text)
    return "\n\n".join(out)


# --- markdown parsing (the subset this module writes) ------------------------------------

_LIST_ITEM = re.compile(r"^(-|\d+\.) (.*)$")
_HEADING = re.compile(r"^(#{1,6}) (.*)$")
_FENCE = re.compile(r"^(`{3,})$")
_PUNCT = set("!\"#$%&'()*+,-./:;<=>?@[\\]^_`{|}~")


def _starts_block(line: str) -> bool:
    return bool(_LIST_ITEM.match(line) or _HEADING.match(line) or _FENCE.match(line))


def parse_markdown(text: str) -> list[Node]:
    lines = text.split("\n")
    blocks: list[Node] = []
    i = 0
    while i < len(lines):
        line = lines[i]
        if not line.strip() or line == "<!-- -->":
            i += 1
            continue
        if fence := _FENCE.match(line):
            body: list[str] = []
            i += 1
            while i < len(lines) and lines[i] != fence.group(1):
                body.append(lines[i])
                i += 1
            i += 1
            blocks.append(("pre", "\n".join(body)))
            continue
        if heading := _HEADING.match(line):
            blocks.append(("h", len(heading.group(1)), _parse_inline(heading.group(2))))
            i += 1
            continue
        if item := _LIST_ITEM.match(line):
            ordered = item.group(1) != "-"
            items: list[list[Node]] = []
            while i < len(lines) and (m := _LIST_ITEM.match(lines[i])):
                if (m.group(1) != "-") != ordered:
                    break
                width = len(m.group(1)) + 1
                content = [m.group(2)]
                i += 1
                while i < len(lines) and lines[i].startswith(" " * width) and lines[i].strip():
                    content.append(lines[i][width:])
                    i += 1
                items.append(parse_markdown("\n".join(content)))
            blocks.append(("list", ordered, items))
            continue
        para = [line]
        i += 1
        while i < len(lines) and lines[i].strip() and not _starts_block(lines[i]):
            if lines[i] == "<!-- -->":
                break
            para.append(lines[i])
            i += 1
        blocks.append(("p", _parse_paragraph(para)))
    return normalize(blocks)


def _parse_paragraph(lines: list[str]) -> list[Node]:
    nodes: list[Node] = []
    for n, line in enumerate(lines):
        hard = line.endswith("\\") and not line.endswith("\\\\")
        body = line[:-1] if hard else line
        nodes.extend(_parse_inline(body))
        if n < len(lines) - 1:
            nodes.append(("br",) if hard else ("text", " "))
    return nodes


def _parse_inline(s: str) -> list[Node]:
    nodes, _ = _inline_until(s, 0, None)
    return nodes


def _inline_until(s: str, i: int, closer: str | None) -> tuple[list[Node], int]:
    nodes: list[Node] = []
    buf: list[str] = []

    def flush() -> None:
        if buf:
            nodes.append(("text", "".join(buf)))
            buf.clear()

    while i < len(s):
        if closer and s.startswith(closer, i):
            flush()
            return nodes, i + len(closer)
        ch = s[i]
        if ch == "\\" and i + 1 < len(s) and s[i + 1] in _PUNCT:
            buf.append(s[i + 1])
            i += 2
        elif ch == "`":
            run = re.match(r"`+", s[i:]).group(0)
            end = s.find(run, i + len(run))
            if end == -1:
                buf.append(run)
                i += len(run)
                continue
            content = s[i + len(run) : end]
            if len(content) > 1 and content.startswith(" ") and content.endswith(" "):
                content = content[1:-1]
            flush()
            nodes.append(("code", content))
            i = end + len(run)
        elif s.startswith("**", i):
            inner, j = _inline_until(s, i + 2, "**")
            if j == -1:
                buf.append("**")
                i += 2
                continue
            flush()
            nodes.append(("strong", inner))
            i = j
        elif ch == "*":
            inner, j = _inline_until(s, i + 1, "*")
            if j == -1:
                buf.append("*")
                i += 1
                continue
            flush()
            nodes.append(("em", inner))
            i = j
        elif ch == "[":
            inner, j = _inline_until(s, i + 1, "]")
            m = re.match(r"\(([^\s()<>\\]+)\)", s[j:]) if j != -1 else None
            if m is None:
                buf.append("[")
                i += 1
                continue
            flush()
            nodes.append(("link", m.group(1), inner))
            i = j + m.end()
        else:
            buf.append(ch)
            i += 1
    flush()
    return nodes, (-1 if closer else i)


# --- public entry points ------------------------------------------------------------------


def map_text(node: Any, transform: Callable[[str], str]) -> Any:
    """Apply ``transform`` to every piece of document text (not tags or link targets)."""
    if isinstance(node, list):
        return [map_text(child, transform) for child in node]
    if isinstance(node, str):
        return transform(node)  # table cells
    if not isinstance(node, tuple) or not node:
        return node
    if node[0] == "link":
        return (node[0], node[1], map_text(node[2], transform))
    return (
        node[0],
        *(map_text(x, transform) if isinstance(x, (list, tuple, str)) else x for x in node[1:]),
    )


def convert_html(html: str, transform: Callable[[str], str] | None = None) -> Converted:
    """Convert one HTML field; ``exact`` only if nothing was lost and it round-trips.

    ``transform`` (aliases, redactions) rewrites the decoded document text before it is
    rendered, so its output is escaped like any other text.
    """
    tree, lossy = html_to_tree(html)
    if transform is not None:
        tree = map_text(tree, transform)
    markdown = tree_to_markdown(tree)
    reasons = list(lossy)
    if not reasons and parse_markdown(markdown) != tree:
        reasons.append("does not round-trip")
    return Converted(
        markdown=markdown,
        fidelity="lossy" if reasons else "exact",
        source_sha256=sha256(html),
        published_sha256=sha256(markdown),
        reasons=reasons,
    )


class _StepsParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.steps: list[list[str]] = []
        self.current: list[str] | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "step":
            self.steps.append([])
        elif tag == "parameterizedstring" and self.steps:
            self.current = []

    def handle_endtag(self, tag: str) -> None:
        if tag == "parameterizedstring" and self.current is not None:
            self.steps[-1].append("".join(self.current))
            self.current = None

    def handle_data(self, data: str) -> None:
        if self.current is not None:
            self.current.append(data)


def convert_steps(xml: str, transform: Callable[[str], str] | None = None) -> Converted:
    """Test Case steps (``Microsoft.VSTS.TCM.Steps``) as an ordered list; always ``lossy``.

    Each step's action and expected result are HTML inside the steps XML. The list is
    readable, but nothing turns it back into steps XML yet, so it is never ``exact``.
    """
    parser = _StepsParser()
    parser.feed(xml)
    parser.close()
    items: list[list[Node]] = []
    for step in parser.steps:
        action = html_to_tree(step[0] if step else "")[0]
        blocks = list(action) or [("p", [("text", "(no action)")])]
        if len(step) > 1 and (expected := html_to_tree(step[1])[0]):
            first = expected[0]
            if first[0] == "p":
                expected = [("p", [("text", "Expected: "), *first[1]]), *expected[1:]]
            blocks += expected
        items.append(blocks)
    tree: list[Node] = [("list", True, items)] if items else []
    if transform is not None:
        tree = map_text(tree, transform)
    markdown = tree_to_markdown(tree)
    return Converted(markdown, "lossy", sha256(xml), sha256(markdown), ["test steps"])
