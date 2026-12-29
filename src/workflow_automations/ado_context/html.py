"""ADO HTML to the document tree of ``backlog_sync.html_md``, without losing text.

Text fields hold what people pasted from Word, Outlook and consoles: unclosed anchors,
headings inside bold, blocks inside table cells. So the HTML is parsed into elements
in steps. ``_Reader`` lists its tags and text. ``_hide`` replaces links to people and work
items in that list, where an anchor still reaches to its own end tag whatever lies between.
``_Tree`` builds elements with a browser's rules for missing end tags, ``_Cleaner`` marks
what Markdown cannot show, and ``_Flow`` makes the blocks. At the end the letters of the
elements and of the blocks are compared: a difference is reported as a note.
"""

from __future__ import annotations

import html
import re
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from html.parser import HTMLParser
from itertools import groupby
from typing import Any
from urllib.parse import quote, unquote

from workflow_automations.backlog_sync.html_md import Node, normalize

_VOID = {
    "area",
    "base",
    "br",
    "col",
    "embed",
    "hr",
    "img",
    "input",
    "link",
    "meta",
    "source",
    "wbr",
}
_HEADINGS = {f"h{n}": n for n in range(1, 7)}
_LISTS = {"ul", "ol"}
_CELLS = {"td", "th"}
_BLOCKS = {
    *("address", "article", "aside", "blockquote", "body", "caption", "center", "dd", "details"),
    *("div", "dl", "dt", "fieldset", "figcaption", "figure", "footer", "form", "header", "hr"),
    *("main", "nav", "p", "section", "summary", "table", "tbody", "td", "tfoot", "th", "thead"),
    "tr",
}
_FORMATS = {"b": "strong", "strong": "strong", "i": "em", "em": "em"}
_CODE = {"code", "kbd", "samp", "tt"}
_STRUCK = {"s", "strike", "del"}
_MEDIA = {"audio", "canvas", "embed", "iframe", "img", "object", "svg", "video"}
_NOT_TEXT = {"script", "style"}
_INLINE = {
    *("a", "abbr", "acronym", "bdi", "bdo", "big", "button", "cite", "colgroup", "data", "dfn"),
    *("font", "head", "html", "ins", "label", "legend", "mark", "nobr", "noscript", "option"),
    *("picture", "q", "ruby", "rp", "rt", "select", "small", "span", "sub", "sup", "textarea"),
    *("time", "title", "u", "var"),
}
_KNOWN = {
    *(_VOID | _LISTS | _BLOCKS | _CODE | _STRUCK | _MEDIA | _NOT_TEXT | _INLINE),
    *(_HEADINGS.keys() | _FORMATS.keys()),
    *("li", "pre"),
}
# Names that people also use as placeholders: <object>, <time>. Without an attribute they
# are text. A field is markup only when it has a tag that is not one of these.
_AMBIGUOUS = {
    *("area", "audio", "base", "button", "canvas", "col", "data", "details", "embed", "footer"),
    *("form", "head", "header", "input", "label", "link", "main", "meta", "object", "option"),
    *("picture", "section", "select", "source", "summary", "time", "title", "var", "video"),
}
_OFFICE = re.compile(r"(?:o|v|w|m|x|p|st1):", re.IGNORECASE)
_MARKUP = re.compile(
    rf"</?(?:{'|'.join(sorted(_KNOWN - _AMBIGUOUS))}|o:p)(?:\s[^>]*|/)?>", re.IGNORECASE
)
_CUT_OFF = re.compile(r"<!--(?:(?!-->).)*\Z|<[A-Za-z/?][^<>]*\Z", re.DOTALL)
_MAX_DEPTH = 60  # deeper elements add no structure; their text is kept
_STRUCTURE = _LISTS | {"pre", "table", "li"}
_LINES = _BLOCKS | _LISTS | _HEADINGS.keys() | {"li", "pre"}

_WORK_ITEM_URL = re.compile(
    r"/_workitems(?=[/?#]|$)|/_apis/wit/workitems(?=[/?#]|$)|[/.]wi\.aspx|/workitems?/\d"
    r"|[?&#](?:workitem|workitemid|wiid)=\d",
    re.IGNORECASE,
)
_WORK_ITEM_ID = re.compile(
    r"/_?workitems?(?:/[a-z_]+)*/(\d+)|[?&#](?:id|workitem|workitemid|wiid)=(\d+)", re.IGNORECASE
)
_PERSON_URL = re.compile(r"(?:mailto|sip|sips|tel|im):", re.IGNORECASE)
_NO_LINK = re.compile(r"(?:#|javascript:|data:|about:|$)", re.IGNORECASE)
_STRUCK_STYLE = re.compile(r"text-decoration[^;]*line-through", re.IGNORECASE)
IMAGE = "(image not copied)"


@dataclass
class Text:
    """One converted field."""

    tree: list[Node]
    images: int = 0
    notes: list[str] = field(default_factory=list)  # what the Markdown cannot show


@dataclass
class _Element:
    tag: str
    attrs: dict[str, str]
    kids: list[_Element | str] = field(default_factory=list)


def _one_break(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


@dataclass
class _Token:
    kind: str  # start, end or text
    value: str  # the tag's name, or the text
    attrs: dict[str, str] = field(default_factory=dict)
    empty: bool = False  # <tag/>


def _is_tag(tag: str) -> bool:
    return tag in _KNOWN or bool(_OFFICE.match(tag))


class _Reader(HTMLParser):
    """The tags and texts in order; what is not a tag is text."""

    def __init__(self, ended: set[str]) -> None:
        super().__init__(convert_charrefs=True)
        self.tokens: list[_Token] = []
        self.ended = ended  # names that have an end tag

    def set_cdata_mode(self, elem: str, **options: Any) -> None:
        if elem in _NOT_TEXT:  # not <title>: a placeholder would make the rest raw text
            super().set_cdata_mode(elem, **options)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if not _is_tag(tag) or (tag in _AMBIGUOUS and not attrs and tag not in self.ended):
            self.handle_data(self.get_starttag_text() or "")  # vector<int>, <jane@example.test>
            return
        self.tokens.append(_Token("start", tag, {name: value or "" for name, value in attrs}))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        count = len(self.tokens)
        self.handle_starttag(tag, attrs)
        for token in self.tokens[count:]:
            token.empty = True

    def handle_endtag(self, tag: str) -> None:
        if _is_tag(tag):
            self.tokens.append(_Token("end", tag))
        else:
            self.handle_data(f"</{tag}>")

    def handle_data(self, data: str) -> None:
        self.tokens.append(_Token("text", _one_break(data)))

    def handle_pi(self, data: str) -> None:
        self.handle_data(f"<?{data}>")

    def unknown_decl(self, data: str) -> None:
        if not re.match(r"\s*(?:end)?if\b", data, re.IGNORECASE):  # Office conditions
            self.handle_data(data.removeprefix("CDATA["))


class _Tree:
    """Elements from tokens, with the end tags that people leave out."""

    def __init__(self, tokens: list[_Token]) -> None:
        self.root = _Element("body", {})
        self.open = [self.root]
        for token in tokens:
            if token.kind == "text":
                self.open[-1].kids.append(token.value)
            elif token.kind == "start":
                self._start(token)
            else:
                self._end(token.value)

    def _close(self, tags: set[str], within: set[str]) -> None:
        """Close the innermost open element of ``tags``, unless one of ``within`` is nearer."""
        for depth in range(len(self.open) - 1, 0, -1):
            if self.open[depth].tag in tags:
                del self.open[depth:]
                return
            if self.open[depth].tag in within:
                return

    def _start(self, token: _Token) -> None:
        tag = token.value
        if tag == "li":
            self._close({"li"}, _LISTS | {"table"})
        elif tag in _CELLS:
            self._close(_CELLS, {"table"})
        elif tag == "tr":
            self._close({"tr"}, {"table"})
        elif tag == "a":
            self._close({"a"}, _CELLS)
        elif tag in _BLOCKS | _LISTS | _HEADINGS.keys() | {"pre"}:
            self._close({"p"}, _CELLS | _LISTS | {"table", "li", "div", "blockquote"})
        element = _Element(tag, token.attrs)
        if tag in _VOID or token.empty:
            self.open[-1].kids.append(element)
        elif len(self.open) < _MAX_DEPTH:
            self.open[-1].kids.append(element)
            self.open.append(element)
        elif tag not in _INLINE:
            self.open[-1].kids.append(_Element("br", {}))

    def _end(self, tag: str) -> None:
        if tag == "br":
            self.open[-1].kids.append(_Element("br", {}))
        table_part = tag in _CELLS | {"table", "tr", "tbody", "thead", "tfoot", "caption"}
        for depth in range(len(self.open) - 1, 0, -1):
            if self.open[depth].tag == tag:
                del self.open[depth:]
                return
            if self.open[depth].tag == "table" or (
                self.open[depth].tag in _CELLS and not table_part
            ):
                return


def _hidden_link(token: _Token) -> str | None:
    """What stands in for a mention or a link to a person or work item, else None."""
    if "data-vss-mention" in token.attrs:
        return "(person)"
    if token.value != "a":
        return None
    href = token.attrs.get("href", "").strip()
    return "(person)" if _PERSON_URL.match(href) else work_item(href)


def _link_end(tokens: list[_Token], start: int) -> tuple[int, bool]:
    """(index of the last token of the link at ``start``, whether it has its end tag).

    Blocks in between do not end it. Another link does, and then everything up to the end
    of the element around it is taken: where the link's text stopped is unknown.
    """
    tag, inside = tokens[start].value, 0
    for i in range(start + 1, len(tokens)):
        token = tokens[i]
        if token.kind == "start" and token.value == tag and not token.empty:
            if tag == "a" and ("href" in token.attrs or _hidden_link(token)):
                break
            inside += 1
        elif token.kind == "end" and token.value == tag:
            if not inside:
                return i, True
            inside -= 1
    depth = 0
    for i in range(start + 1, len(tokens)):
        token = tokens[i]
        if token.kind == "text" or token.value in _VOID or token.empty:
            continue
        if token.kind == "start" and token.value == tag == "a":
            return i - 1, False
        if token.value in _LINES:
            depth += 1 if token.kind == "start" else -1
            if depth < 0:
                return i - 1, False
    return len(tokens) - 1, False


def _hide(tokens: list[_Token], note: Callable[[str], None]) -> list[_Token]:
    """Replace links to people and work items; tags inside them stay, so that all still fit."""
    out: list[_Token] = []
    i = 0
    while i < len(tokens):
        token = tokens[i]
        shown = _hidden_link(token) if token.kind == "start" else None
        if shown is None:
            out.append(token)
            i += 1
            continue
        end, closed = _link_end(tokens, i)
        inner = tokens[i + 1 : end if closed else end + 1]
        text = "".join(t.value for t in inner if t.kind == "text")
        if "data-vss-mention" in token.attrs and (number := re.match(r"\s*#(\d+)", text)):
            shown = f"#{number.group(1)}"
        if not closed and text.strip():
            note("Text after a link without an end is left out; read it in ADO.")
        elif any(t.kind == "end" and t.value in _LINES for t in inner):
            note("The text of a link over several lines is left out; read it in ADO.")
        out.append(_Token("text", shown))
        out += [t for t in inner if t.kind != "text" and t.value != token.value]
        i = end + 1
    return out


def _text(kids: list[_Element | str]) -> str:
    return "".join(k if isinstance(k, str) else _text(k.kids) for k in kids)


def _find(element: _Element, tags: set[str], stop: set[str] = frozenset()) -> Iterator[_Element]:
    """Descendants with one of ``tags``, not looking below ``stop``."""
    for kid in element.kids:
        if isinstance(kid, _Element):
            if kid.tag in tags:
                yield kid
            if kid.tag not in stop:
                yield from _find(kid, tags, stop)


def _rows(table: _Element) -> list[list[_Element]]:
    rows = [list(_find(tr, _CELLS, _CELLS | {"table"})) for tr in _find(table, {"tr"}, {"table"})]
    return [row for row in rows if row]


def work_item(href: str) -> str | None:
    """What stands in for a link to a work item, or None for any other link."""
    url = unquote(href)
    if not _WORK_ITEM_URL.search(url):
        return None
    number = _WORK_ITEM_ID.search(url)
    return f"#{number.group(1) or number.group(2)}" if number else "(work item)"


class _Cleaner:
    def __init__(self) -> None:
        self.images = 0
        self.notes: list[str] = []

    def note(self, text: str) -> None:
        if text not in self.notes:
            self.notes.append(text)

    def clean(self, element: _Element, flat: bool = False) -> None:
        """Replace in place; ``flat`` is for cells and code blocks, which hold plain text."""
        kids: list[_Element | str] = []
        for kid in element.kids:
            if isinstance(kid, str):
                kids.append(kid)
                continue
            if kid.tag in _NOT_TEXT:
                continue
            if kid.tag in _MEDIA:  # what it holds is shown when the media can't be
                self.images += 1
                kids.append(IMAGE)
            elif kid.tag == "input" and kid.attrs.get("type", "").lower() == "checkbox":
                kids.append("[x] " if "checked" in kid.attrs else "[ ] ")
            if kid.tag == "table" and not flat:
                rows = _rows(kid)
                if all(len(row) == 1 for row in rows):
                    kid.tag = "div"  # one column: a frame around ordinary text
                else:
                    self._table(kid, rows)
            self.clean(kid, flat or kid.tag in ("pre", "table"))
            self._mark(kid, flat)
            kids.append(kid)
        element.kids = kids

    def _table(self, table: _Element, rows: list[list[_Element]]) -> None:
        if any("rowspan" in cell.attrs for row in rows for cell in row):
            self.note("Merged table cells are shown as separate cells.")
        if any(_has(cell, _STRUCTURE) for row in rows for cell in row):
            self.note("Lists or code inside a table cell are shown on one line.")

    def _mark(self, element: _Element, flat: bool) -> None:
        """Meaning that Markdown carries as characters."""
        text = _text(element.kids).strip()
        if not text:
            return
        if element.tag in ("sup", "sub"):
            sign = "^" if element.tag == "sup" else "_"
            simple = text.isalnum()
            element.kids = [sign, *([] if simple else ["("]), *element.kids]
            element.kids += [] if simple else [")"]
        elif element.tag in _STRUCK or _STRUCK_STYLE.search(element.attrs.get("style", "")):
            element.kids = ["~~", *element.kids, "~~"]
        elif element.tag == "a":
            href = element.attrs.get("href", "").strip()
            if _NO_LINK.match(href) or text == IMAGE:
                element.attrs.pop("href", None)
            elif flat and href != text:
                element.kids.append(f" <{href}>")
        elif element.tag == "ol" and element.attrs.get("start", "1").strip() != "1":
            self.note("A numbered list that does not start at 1 in ADO starts at 1 here.")


def _has(element: _Element, tags: set[str]) -> bool:
    return next(_find(element, tags), None) is not None


def _flat(kids: list[_Element | str]) -> str:
    """Plain text with a line for every block."""
    out = ""
    for kid in kids:
        if isinstance(kid, str):
            out += kid
        elif kid.tag == "br":
            out += "\n"
        elif kid.tag in _LINES:
            space = " " if kid.tag in _CELLS else "\n"
            inner = _flat(kid.kids).strip("\n")
            out = (out if not out or out[-1] in " \n" else out + space) + inner + space
        else:
            out += _flat(kid.kids)
    return out


def _target(href: str) -> str:
    """A link target without the characters that end one in Markdown."""
    return re.sub(r"[\s()<>\\]", lambda m: quote(m[0], safe=""), href.strip())


def split_lines(inlines: list[Node]) -> list[list[Node]]:
    lines: list[list[Node]] = [[]]
    for node in inlines:
        if node[0] == "br":
            lines.append([])
        else:
            lines[-1].append(node)
    return lines


class _Flow:
    """Elements to blocks. Formatting is kept per run of text, so it may span blocks."""

    def __init__(self) -> None:
        self.out: list[Node] = []
        self.runs: list[tuple[Node, tuple]] = []  # (leaf, formats around it)

    @classmethod
    def blocks(cls, kids: list[_Element | str], formats: tuple = ()) -> list[Node]:
        flow = cls()
        flow.add(kids, formats)
        flow.end()
        return flow.out

    def end(self) -> None:
        if self.runs:
            self.out.append(("p", _nest(self.runs)))
            self.runs = []

    def add(self, kids: list[_Element | str], formats: tuple, code: bool = False) -> None:
        for kid in kids:
            if isinstance(kid, str):
                self.runs.append((("code" if code else "text", kid), formats))
                continue
            tag = kid.tag
            if tag == "br":
                self.runs.append((("br",), ()))
            elif tag in _FORMATS:
                mark = (_FORMATS[tag],)
                self.add(kid.kids, formats if mark in formats else (*formats, mark), code)
            elif tag == "a" and kid.attrs.get("href"):
                href = re.sub(
                    r"[\s()<>\\]", lambda m: quote(m[0], safe=""), kid.attrs["href"].strip()
                )
                self.add(kid.kids, (("link", href), *formats), code)
            elif tag in _CODE:
                self.add(kid.kids, formats, True)
            elif tag in _LISTS or tag == "li":
                self.end()
                self._list(kid, formats)
            elif tag == "pre":
                self.end()
                self.out.append(("pre", _flat(kid.kids).strip("\n")))
            elif tag == "table":
                self.end()
                self._table(kid)
            elif tag in _HEADINGS and not _has(kid, _STRUCTURE):
                self.end()
                self._heading(_HEADINGS[tag], self.blocks(kid.kids, formats))
            elif tag in _BLOCKS or tag in _HEADINGS:
                self.end()
                self.add(kid.kids, formats, code)
                self.end()
            else:
                self.add(kid.kids, formats, code)

    def _heading(self, level: int, blocks: list[Node]) -> None:
        """One line is the heading; what follows a line break inside it is text."""
        lines = [line for block in normalize(blocks) for line in split_lines(block[-1])]
        for n, line in enumerate(line for line in lines if line):
            self.out.append(("p", line) if n else ("h", level, line))

    def _list(self, element: _Element, formats: tuple) -> None:
        if element.tag == "li":  # outside a list
            self.out.append(("list", False, [self.blocks(element.kids, formats)]))
            return
        items: list[list[Node]] = []
        for kid in element.kids:
            if isinstance(kid, _Element) and kid.tag == "li":
                items.append(self.blocks(kid.kids, formats))
            elif blocks := normalize(self.blocks([kid], formats)):
                # A list directly in a list is how editors indent: it belongs to the item above.
                if not items:
                    items.append([])
                items[-1].extend(blocks)
        self.out.append(("list", element.tag == "ol", items))

    def _table(self, table: _Element) -> None:
        def outside(element: _Element) -> list[_Element | str]:
            kept: list[_Element | str] = []
            for kid in element.kids:
                if isinstance(kid, str) or kid.tag not in _CELLS | {
                    "tr",
                    "tbody",
                    "thead",
                    "tfoot",
                }:
                    kept.append(kid)
                elif kid.tag not in _CELLS:
                    kept += outside(kid)
            return kept

        self.out += self.blocks(outside(table))  # a caption, or text beside the cells
        rows = []
        for row in _rows(table):
            cells: list[str] = []
            for cell in row:
                span = cell.attrs.get("colspan", "1").strip()
                width = min(int(span), 50) if span.isascii() and span.isdigit() else 1
                cells += [" ".join(_flat(cell.kids).split()), *[""] * (width - 1)]
            rows.append(cells)
        self.out.append(("table", rows))


def _nest(runs: list[tuple[Node, tuple]]) -> list[Node]:
    out: list[Node] = []
    for mark, group in groupby(runs, key=lambda run: run[1][0] if run[1] else None):
        members = list(group)
        if mark is not None:
            out.append((*mark, _nest([(leaf, formats[1:]) for leaf, formats in members])))
            continue
        for kind, leaves in groupby((leaf for leaf, _ in members), key=lambda leaf: leaf[0]):
            if kind == "code":
                text = " ".join("".join(leaf[1] for leaf in leaves).split("\n"))
                # Edge spaces are not code, and a blank run is not code at all.
                lead, trail = text[:1].isspace(), text[-1:].isspace()
                out += [("text", " ")] if lead else []
                out += [("code", text.strip())] if text.strip() else []
                out += [("text", " ")] if trail else []
            else:
                out += leaves
    return out


def tree_text(node: Any) -> str:
    """All text of a tree or a part of it."""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return "".join(tree_text(child) for child in node)
    if node[0] in ("link", "h", "list"):
        return tree_text(node[2])
    return "".join(tree_text(part) for part in node[1:])


def _letters(text: str) -> Counter[str]:
    return Counter("".join(text.split()))


def _plain_field(value: str) -> list[Node]:
    """A field without markup: its line breaks are content."""
    blocks: list[Node] = []
    for paragraph in re.split(r"\n\s*\n", _one_break(html.unescape(value)).strip()):
        inlines: list[Node] = []
        for line in paragraph.split("\n"):
            inlines += [("br",), ("text", line)] if inlines else [("text", line)]
        blocks.append(("p", inlines))
    return normalize(blocks)


def clean_text(value: str) -> str:
    """One kind of line break, and no half characters, which no file can hold."""
    return _one_break(value).encode("utf-16", "surrogatepass").decode("utf-16", "replace")


def to_tree(value: str) -> Text:
    """Convert one field."""
    value = clean_text(value)
    if not _MARKUP.search(value):
        return Text(_plain_field(value))
    cleaner = _Cleaner()
    if cut_off := _CUT_OFF.search(value):
        value = value[: cut_off.start()]
        cleaner.note("The text ends inside a tag or a comment; read the end in ADO.")
    for tag in _NOT_TEXT:
        if len(re.findall(rf"<{tag}\b", value, re.I)) > len(re.findall(rf"</{tag}\b", value, re.I)):
            cleaner.note(f"Text after a <{tag}> without an end is left out; read it in ADO.")
    reader = _Reader({name.lower() for name in re.findall(r"</([a-zA-Z][\w-]*)", value)})
    reader.feed(value)
    reader.close()
    root = _Tree(_hide(reader.tokens, cleaner.note)).root
    cleaner.clean(root)
    tree = normalize(_Flow.blocks(root.kids))
    if _letters(_text(root.kids)) != _letters(tree_text(tree)):
        cleaner.note("Some text could not be carried over; read it in ADO.")
    return Text(tree, cleaner.images, cleaner.notes)
