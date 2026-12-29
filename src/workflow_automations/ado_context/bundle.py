"""Work items to context files: what may be shown, the templates, and the files.

See docs/specs/ado-context.md. Each source has one file at a fixed path, so a requirement
that a reviewer approved once shows up unchanged in the next bundle that needs it.
"""

from __future__ import annotations

import html
import json
import os
import re
import tempfile
from collections import Counter
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any
from urllib.parse import unquote

from workflow_automations.ado_common.snapshot import RawSnapshot
from workflow_automations.ado_common.updates import IDENTITY_FIELDS, _is_identity
from workflow_automations.ado_common.workitem import safe_int
from workflow_automations.ado_context.fetch import (
    SPEC_DIRS,
    Item,
    is_remote,
    parents,
    targets,
)
from workflow_automations.ado_context.html import IMAGE, clean_text, to_tree
from workflow_automations.ado_context.sections import (
    LABELS,
    TASK_LABELS,
    UNLABELLED,
    label_index,
    render,
    split_labels,
)
from workflow_automations.backlog_sync.capture import Record
from workflow_automations.backlog_sync.gate import disclosure_tier
from workflow_automations.backlog_sync.html_md import normalize, plain_view
from workflow_automations.backlog_sync.policy import BUILTIN_HARD, Policy, Rule

TASK_DIR = "tasks"
TEMPLATES = {
    "Bug": "bug@1",
    "Task": "task@1",
    **{t: f"{t.lower().replace(' ', '-')}@1" for t in SPEC_DIRS},
}
TITLE = "System.Title"
DESCRIPTION = "System.Description"
CRITERIA = "Microsoft.VSTS.Common.AcceptanceCriteria"

# Section of the Bug template -> heading.
BUG_SECTIONS = {
    "report": "Report",
    "observed": "Observed",
    "expected": "Expected",
    "reproduce": "How to reproduce",
    "environment": "Environment",
    "found-in": "Found in",
    "evidence": "Evidence",
    "fix-on": "Fix needed on",
}
REQUIRED = ("observed", "expected", "reproduce")
# Section -> the ADO fields that fill it. ``report`` fields are cut at their labels.
BUG_FIELDS: dict[str, tuple[str, ...]] = {
    "report": ("Microsoft.VSTS.TCM.ReproSteps", DESCRIPTION),
    "environment": ("Microsoft.VSTS.TCM.SystemInfo",),
    "found-in": ("Microsoft.VSTS.Build.FoundIn",),
}

TASK_SECTIONS = {"description": "Description", "done": "Done when"}
TASK_FIELDS: dict[str, tuple[str, ...]] = {"description": (DESCRIPTION,), "done": (CRITERIA,)}


@dataclass(frozen=True)
class Layout:
    """How the fields of a requested type become the sections of its file."""

    fields: Mapping[str, tuple[str, ...]]  # section -> the ADO fields that fill it
    usual: Mapping[str, tuple[str, ...]]  # the same without the options of this run
    labels: Mapping[str, tuple[str, ...]]
    text: str  # the section whose fields are cut at their labels


def layouts(
    bug_fields: Mapping[str, tuple[str, ...]] = BUG_FIELDS,
    bug_labels: Mapping[str, tuple[str, ...]] = LABELS,
    task_fields: Mapping[str, tuple[str, ...]] = TASK_FIELDS,
    task_labels: Mapping[str, tuple[str, ...]] = TASK_LABELS,
) -> dict[str, Layout]:
    return {
        "Bug": Layout(bug_fields, BUG_FIELDS, bug_labels, "report"),
        "Task": Layout(task_fields, TASK_FIELDS, task_labels, "description"),
    }


def _has_words(markdown: str) -> bool:
    """Whether anything but images, list marks and punctuation is there."""
    text = re.sub(r"^\s*(?:(?:\d+[.)]|[-*])\s+)*(?:\\?\[[ xX]\\?\])?", "", markdown, flags=re.M)
    return re.search(r"\w", text.replace(IMAGE, "")) is not None


# A build number such as 5.2.1.118 looks like an address, so in this tool the built-in
# address rule asks the reviewer instead of stopping the file.
_SOFT = frozenset({"ipv4"})
_EMAIL = Rule("email", re.compile(r"(?<![\w.+-])[\w.+-]+@[\w-]+(?:\.[\w-]+)+"), False)
# ADO's "copy link" writes the target's title behind the link: "Bug 900: title".
_LINK_TITLE = Rule(
    "work-item-text",
    re.compile(r"(?:#\d+|\(work item\))\s*[:\u2013\u2014-]\s*\S[^\n]*"),
    False,
)
_MARKS = re.compile(r"[*`~]+|(?<!\w)_+|_+(?!\w)")
_CELL_END = re.compile(r"(?<!\\) \| ")
_LIST_MARK = re.compile(
    r"^[ \t\u00a0]*"
    r"(?:(?:[-+>\u2013\u2014\u2022\u00b7\u25aa\u25cf\u25e6]|\(?\w{1,3}[.)])[ \t\u00a0]+)*",
    re.MULTILINE,
)
_TIME = (
    r"(?:\d{4}-\d\d-\d\d(?:[T ]\d{1,2}:\d\d(?::\d\d)?)?|\d{1,2}:\d\d(?::\d\d)?)"
    r"(?:[.,]\d+)?(?:Z| ?[+-]\d\d:?\d\d)?"
)
_LINE_TIME = re.compile(rf"^[ \t\u00a0\[(\\]*{_TIME}\\?[\])]?[ \t\u00a0]*[:;,|]?", re.MULTILINE)
# The time that starts a log line after a line "Password:" is not a password.
_TIME_AS_VALUE = re.compile(rf"[^:=]*[:=]\s*\\?[\[(]?{_TIME}(?:[;,|\]):\\].*)?", re.DOTALL)
_REVISION = re.compile(r"^source_revision: .*\n", re.MULTILINE)


# Fields that may not fill a section: they name people or hold a comment.
PRIVATE_FIELDS = frozenset(n.casefold() for n in (*IDENTITY_FIELDS, "System.History"))
TITLE_HIDDEN = "(title not shown)"


class BundleError(ValueError):
    """The bundle cannot be written as asked; no file was changed."""


class _RefusedItem(ValueError):
    """This item gets no file; the message quotes nothing from it."""


@dataclass
class ContextFile:
    """One file of the bundle, before it is written."""

    ado_id: int
    kind: str
    path: str
    text: str
    missing: list[str] = field(default_factory=list)
    review: dict[str, list[str]] = field(default_factory=dict)  # rule -> what it matched
    result: str = ""  # new, changed or unchanged


@dataclass
class Bundle:
    files: list[ContextFile] = field(default_factory=list)
    refused: dict[int, str] = field(default_factory=dict)  # requested items without a file
    notes: list[str] = field(default_factory=list)  # private: not for the bundle


def _record(item: Item) -> Record:
    rev = safe_int(item["fields"].get("System.Rev")) or 0
    return Record(item["id"], rev, item["fields"], item["relations"], "", [])


def _one_line(value: Any) -> str:
    return " ".join(clean_text(str(value or "")).split())


def _pairs(text: str) -> str:
    """``name: value`` lines for table cells: with the next cell, and with the column's head."""
    out: list[str] = []
    head: list[str] | None = None
    for line in text.split("\n"):
        if not (line.startswith("| ") and line.endswith(" |")):
            if not line.startswith("|---"):
                head = None
            continue
        cells = [_LIST_MARK.sub("", c.strip()) for c in _CELL_END.split(line[1:-1] + " ")]
        filled = [c for c in cells if c]
        names = list(zip(filled, filled[1:], strict=False))
        if head is None:
            head = cells
        else:
            names += zip(head, cells, strict=False)
        out += [f"{name.rstrip(' :=')}: {value}" for name, value in names]
    return "\n".join(out)


def _views(text: str) -> tuple[list[str], list[str]]:
    """The finished text as a reader sees it, and the same with split values joined.

    A name and its value may stand on two lines, in a list or in two table cells.
    """
    text = text.replace("\\\n", "\n")  # a hard line break
    plain = plain_view(text)
    flat = _LIST_MARK.sub("", text)
    seen = [text, plain, _MARKS.sub("", plain), unquote(plain)]
    return seen, [
        _LIST_MARK.sub("", _MARKS.sub("", plain_view(view))) for view in (flat, _pairs(flat))
    ]


def _keep_colon(match: re.Match[str]) -> str:
    """For "password" above "12:00:01 : value", where the only colon follows the time."""
    return " :" if re.search(r"[ \t\u00a0]:$", match[0]) else " "


def _has_credential(rule: Rule, views: list[str]) -> bool:
    """The rule matches, also when a line's time stands between the name and the value."""
    if any(not _TIME_AS_VALUE.fullmatch(m) for view in views for m in rule.matches(view)):
        return True
    unmarked = (_LIST_MARK.sub("", view) for view in views)  # a mark may precede the time
    untimed = (_LINE_TIME.sub(new, v) for v in unmarked for new in (" ", _keep_colon))
    return any(rule.matches(_LIST_MARK.sub("", v)) for v in untimed)


def _escape(text: str) -> str:
    """Plain text as Markdown."""
    return render(normalize([("p", [("text", text)])]))


class Builder:
    """Builds the files of the requested items from one snapshot."""

    def __init__(
        self,
        snapshot: RawSnapshot,
        policy: Policy | None = None,
        kinds: Mapping[str, Layout] | None = None,
    ) -> None:
        self.items: dict[int, Item] = {item["id"]: item for item in snapshot.items}
        self.policy = policy
        self.kinds = kinds or layouts()
        self.index = {kind: label_index(layout.labels) for kind, layout in self.kinds.items()}
        self.bundle = Bundle()
        self.spec: dict[int, ContextFile | None] = {}

    # -- what may be shown --------------------------------------------------------------
    def _closed(self, item: Item) -> str | None:
        """Why the policy keeps this item out, or None."""
        if self.policy is None:
            return None
        policy = self.policy
        if item["fields"].get("System.WorkItemType") not in SPEC_DIRS:
            policy = replace(policy, types=None)  # policy types name spec items only
        if outside := policy.in_scope(item["fields"]):
            return outside
        if disclosure_tier(_record(item), self.policy, self.bundle.notes) != "open":
            return "restricted by the disclosure policy"
        return None

    def _alias(self, text: str) -> str:
        return self.policy.substitute(text)[0] if self.policy else text

    def _title(self, item: Item, transform: Callable[[str], str] | None = None) -> str:
        return (transform or self._alias)(_one_line(item["fields"].get(TITLE))) or "(no title)"

    def _mark_titles(self, file: ContextFile, near: Iterable[Item]) -> None:
        """Mark titles that are still in the text: in a shared file, or split by formatting."""
        text = _one_line(_views(file.text)[0][2]).casefold()
        titles = self._hidden_titles(self.items[file.ado_id], near)
        if left := [t for t in titles if t.casefold() in text]:
            file.review["hidden-title"] = left

    def _around(self, item: Item) -> list[Item]:
        """The read items that this one leads to: its links, and all parents of those."""
        found: dict[int, Item] = {}
        todo = targets(item)
        while todo:
            ado_id = todo.pop()
            if ado_id not in found and ado_id in self.items:
                found[ado_id] = self.items[ado_id]
                todo += parents(self.items[ado_id])
        return list(found.values())

    def _hidden_titles(self, item: Item, near: Iterable[Item]) -> list[str]:
        """Titles of ``near`` items that are restricted or refused; their files are built by now.

        One word is too common to look for.
        """
        hidden = [i for i in near if self._closed(i) or self.spec.get(i["id"], i) is None]
        titles = {_one_line(i["fields"].get(TITLE)) for i in hidden}
        titles.discard(_one_line(item["fields"].get(TITLE)))
        return sorted((t for t in titles if " " in t), key=len, reverse=True)

    def _without(self, titles: list[str]) -> Callable[[str], str]:
        """The alias transform that also takes these titles out of a requested item's text."""
        if not titles:
            return self._alias
        any_title = "|".join(r"\s+".join(map(re.escape, t.split())) for t in titles)
        pattern = re.compile(rf"(?<!\w)(?:{any_title})(?!\w)", re.IGNORECASE)
        return lambda text: self._alias(pattern.sub(TITLE_HIDDEN, text))

    def _scan(self, sources: list[str], text: str) -> tuple[list[str], dict[str, list[str]]]:
        """(rules that stop the file, rule -> matches for the reviewer)."""
        shown, joined = _views(text)
        everything = [*sources, *(html.unescape(s) for s in sources), *shown, *joined]
        rules = self.policy.rules if self.policy else BUILTIN_HARD
        stop = []
        for rule in (r for r in rules if r.hard and r.id not in _SOFT):
            if rule.id == "credential":
                found = _has_credential(rule, everything)
            else:
                found = any(rule.matches(view) for view in everything)
            if found:
                stop.append(rule.id)
        review: dict[str, list[str]] = {}
        for rule in (*(r for r in rules if not r.hard or r.id in _SOFT), _EMAIL, _LINK_TITLE):
            if matched := dict.fromkeys(m for view in shown for m in rule.matches(view)):
                review.setdefault(rule.id, []).extend(matched)
        if self.policy:
            views = (*shown, _one_line(shown[2]))
            names = (e.name for view in views for e in self.policy.alias_names(view))
            if left := dict.fromkeys(names):
                review["alias-name-remains"] = list(left)
        return stop, review

    # -- files ----------------------------------------------------------------------------
    def _file(
        self,
        item: Item,
        directory: str,
        body: list[str],
        sources: list[str],
        missing: list[str],
        complete: bool,
        transform: Callable[[str], str] | None = None,
    ) -> ContextFile | str:
        """The finished file, or the reason why its text must not be written."""
        kind = item["fields"]["System.WorkItemType"]
        title = self._title(item, transform)
        head = [
            "---",
            f"id: {item['id']}",
            f"type: {kind}",
            f"title: {json.dumps(title, ensure_ascii=False)}",
            f"template: {TEMPLATES[kind]}",
            f"source_revision: {safe_int(item['fields'].get('System.Rev')) or 0}",
            f"completeness: {'complete' if complete else 'incomplete'}",
            "---",
        ]
        gaps = [f"- {m}" for m in missing] or ["Nothing is known to be missing."]
        parts = [f"# {_escape(title)}", *body, "## Missing\n\n" + "\n".join(gaps)]
        text = "\n".join(head) + "\n\n" + "\n\n".join(parts) + "\n"
        raw_title = str(item["fields"].get(TITLE) or "")
        stop, review = self._scan([raw_title, *sources], text)
        if stop:
            return f"its text matches {', '.join(stop)}"
        path = f"{directory}/{item['id']}.md"
        return ContextFile(item["id"], kind, path, text, missing, review)

    def _not_copied(self, item: Item, images: int) -> list[str]:
        """What ADO holds beside the text. No counts: a new comment is not a new text."""
        found = {
            "Images": images,
            "Attachments": sum(r["rel"] == "AttachedFile" for r in item["relations"]),
            "Comments": safe_int(item["fields"].get("System.CommentCount")) or 0,
        }
        return [f"{what} in ADO, not copied." for what, count in found.items() if count]

    def _spec_file(self, ado_id: int) -> ContextFile | None:
        """The file of a requirement, user story or feature; None when it is not shown."""
        if ado_id in self.spec:
            return self.spec[ado_id]
        self.spec[ado_id] = None  # also ends a parent cycle
        item = self.items.get(ado_id)
        if item is None:
            return None
        if why := self._closed(item):
            self.bundle.notes.append(f"#{ado_id} is linked but not shown: {why}")
            return None
        allowed = self.policy.fields if self.policy else (TITLE, DESCRIPTION, CRITERIA)
        if TITLE not in allowed:
            self.bundle.notes.append(f"#{ado_id} is linked but not shown: titles are not allowed")
            return None
        body, sources, missing, notes, images = [], [], [], [], 0
        for name, heading in ((DESCRIPTION, "Description"), (CRITERIA, "Acceptance criteria")):
            value = item["fields"].get(name)
            if name not in allowed:
                missing.append(f"{heading}: not allowed by the policy.")
                continue
            text = to_tree(str(value or ""))
            images += text.images
            notes += text.notes
            sources.append(str(value or ""))
            body.append(f"## {heading}\n\n{render(text.tree, self._alias) or 'Not in ADO.'}")
            if not text.tree and not (heading == "Acceptance criteria" and self._is_feature(item)):
                missing.append(f"{heading}: empty in ADO.")
        above, hidden = [], any(is_remote(r) for r in item["relations"])
        for parent in parents(item):
            kind = self.items.get(parent, {"fields": {}})["fields"].get("System.WorkItemType")
            if kind and kind not in SPEC_DIRS:
                continue  # an Epic only groups
            shown = self._spec_file(parent)
            if shown is None:
                hidden = True
            else:
                above.append(f"- {self._link(shown, '../..')}")
        if above:
            body.append("## Part of\n\n" + "\n".join(above))
        if hidden:
            missing.append("A linked item is not shown.")
        missing += [*dict.fromkeys(notes), *self._not_copied(item, images)]
        kind = item["fields"]["System.WorkItemType"]
        made = self._file(item, SPEC_DIRS[kind], body, sources, missing, not hidden)
        if isinstance(made, str):
            self.bundle.notes.append(f"#{ado_id} is linked but not shown: {made}")
            return None
        self.spec[ado_id] = made
        return made

    @staticmethod
    def _is_feature(item: Item) -> bool:
        return item["fields"].get("System.WorkItemType") == "Feature"

    def _link(
        self, target: ContextFile, up: str, transform: Callable[[str], str] | None = None
    ) -> str:
        title = _escape(self._title(self.items[target.ado_id], transform))
        return f"{target.kind}: [{title}]({up}/{target.path})"

    def _sections(
        self, item: Item, transform: Callable[[str], str]
    ) -> tuple[dict[str, str], list[str], list[str]]:
        """(section -> Markdown, source values, what could not be copied)."""
        kind = item["fields"]["System.WorkItemType"]
        layout = self.kinds[kind]
        trees: dict[str, list] = {}
        sources: list[str] = []
        notes: list[str] = []
        images = 0
        for section, names in layout.fields.items():
            seen: set[str] = set()  # processes that copy one report field into another
            for name in names:
                value = item["fields"].get(name)
                if value is None or not str(value).strip() or str(value) in seen:
                    continue
                usual = name in layout.usual.get(section, ())  # "opening <C:\\x.log>" is a report
                named = not usual and _is_identity(value)
                if named or isinstance(value, (Mapping, list, tuple, set)):
                    raise _RefusedItem(f"field {name} is not text or names a person")
                seen.add(str(value))
                sources.append(str(value))
                text = to_tree(str(value))
                images += text.images
                notes += text.notes
                parts = {section: text.tree}
                if section == layout.text:
                    parts = split_labels(text.tree, self.index[kind])
                for part, blocks in parts.items():
                    trees.setdefault(section if part == UNLABELLED else part, []).extend(blocks)
        gaps = [*dict.fromkeys(notes), *self._not_copied(item, images)]
        return {s: render(t, transform) for s, t in trees.items()}, sources, gaps

    def _requested(self, item: Item) -> ContextFile | str:
        """The file of a Bug or a Task, or the reason why it gets none."""
        for target in targets(item):  # decides which titles this item may not repeat
            linked = self.items.get(target)
            if linked and linked["fields"].get("System.WorkItemType") in SPEC_DIRS:
                self._spec_file(target)
        transform = self._without(self._hidden_titles(item, self._around(item)))
        try:
            sections, sources, gaps = self._sections(item, transform)
        except _RefusedItem as exc:
            return str(exc)
        required, background, others = [], [], Counter()
        hidden = any(is_remote(r) for r in item["relations"])
        for target in targets(item):
            linked = self.items.get(target)
            if linked is None:
                hidden = True
                continue
            kind = str(linked["fields"].get("System.WorkItemType") or "item")
            if kind in SPEC_DIRS:
                shown = self._spec_file(target)
                if shown is None:
                    hidden = True
                else:
                    where = required if kind == "Requirement" else background
                    where.append(f"- {self._link(shown, '..', transform)}")
            elif self._closed(linked):
                hidden = True
            else:
                others[kind] += 1
        is_task = item["fields"]["System.WorkItemType"] == "Task"
        if is_task:
            body, missing = self._task_body(sections, self._done_in_text(item), bool(required))
        else:
            body, missing = self._bug_body(sections)
        if required:
            body.append("## Required behaviour\n\n" + "\n".join(required))
        else:
            what = "can be shown" if hidden else "is linked"
            decide = (
                "If this work changes behaviour, a person decides it before the code."
                if is_task
                else "A person decides the behaviour before the fix."
            )
            body.append(f"## Required behaviour\n\nNot settled: no requirement {what}. {decide}")
            missing.append(f"Required behaviour: no requirement {what}.")
        if background:
            body.append("## Background\n\n" + "\n".join(background))
        if hidden:
            missing.append("A linked item is not shown.")
        for kind, count in sorted(others.items()):
            missing.append(f"{count} linked {_escape(kind)}{'s' if count > 1 else ''}, not copied.")
        missing += gaps
        return self._file(item, TASK_DIR, body, sources, missing, not hidden, transform)

    @staticmethod
    def _bug_body(sections: dict[str, str]) -> tuple[list[str], list[str]]:
        """The Bug's own sections, and which of them are missing."""
        body, missing = [], []
        for section, heading in BUG_SECTIONS.items():
            text = sections.get(section, "")
            if not text and section in REQUIRED:
                if sections.get("report"):
                    text = "Not marked in ADO. Look in Report."
                    missing.append(f"{heading}: not marked in the report.")
                else:
                    text = "Not in ADO."
                    missing.append(f"{heading}: not in ADO.")
            if text:
                body.append(f"## {heading}\n\n{text}")
        return body, missing

    def _done_in_text(self, item: Item) -> bool:
        """Whether the description itself holds words below a "Done when" label."""
        layout = self.kinds["Task"]
        values = (str(item["fields"].get(n) or "") for n in layout.fields[layout.text])
        parts = (split_labels(to_tree(v).tree, self.index["Task"]) for v in values)
        return any(_has_words(render(p.get("done", []))) for p in parts)

    @staticmethod
    def _task_body(
        sections: dict[str, str], done_in_text: bool, has_required: bool
    ) -> tuple[list[str], list[str]]:
        """The Task's own sections. Without a definition of done a person has to approve one."""
        missing = []
        text, done = sections.get("description", ""), sections.get("done", "")
        if not text and done_in_text:  # everything stands below a "Done when" label
            text = "Not marked in ADO. Look in Done when."
            missing.append("Description: not marked in ADO.")
        elif not text:
            text = "Not in ADO."
            missing.append("Description: not in ADO.")
        if not _has_words(done):
            what = "it is only an image in ADO" if IMAGE in done else "it is not marked in ADO"
            done = (
                f"Not settled: there is no definition of done to read, because {what}. "
                "A person approves how the result will be proved before the code."
            )
            if has_required:
                done += " Start from the criteria in the linked requirement, if it has any."
            missing.append(f"Done when: {what.removeprefix('it is ')}.")
        return [f"## Description\n\n{text}", f"## Done when\n\n{done}"], missing

    def _reached(self, item: Item) -> set[int]:
        """The spec items whose files this item's file leads to."""
        found: set[int] = set()
        todo = [t for t in targets(item) if self.spec.get(t)]
        while todo:
            ado_id = todo.pop()
            if ado_id not in found:
                found.add(ado_id)
                todo += [p for p in parents(self.items[ado_id]) if self.spec.get(p)]
        return found

    def build(self, ids: list[int]) -> Bundle:
        """Files for the requested items that may be shown, and the spec items they need."""
        needed: set[int] = set()
        for ado_id in ids:
            item = self.items.get(ado_id)
            if item is None:
                self.bundle.refused[ado_id] = "ADO did not return it"
                continue
            kind = item["fields"].get("System.WorkItemType")
            if kind not in self.kinds:
                self.bundle.refused[ado_id] = f"it is a {kind}; only Bugs and Tasks get a file"
                continue
            made = self._closed(item) or self._requested(item)
            if isinstance(made, str):
                self.bundle.refused[ado_id] = made
                continue
            self.bundle.files.append(made)
            needed |= self._reached(item)
        asked = [self.items[i]["fields"] for i in ids if i in self.items]
        for kind, layout in self.kinds.items():
            same = [f for f in asked if f.get("System.WorkItemType") == kind]
            chosen = {
                n
                for s, names in layout.fields.items()
                for n in names
                if n not in layout.usual.get(s, ())
            }
            for name in sorted(chosen):
                if same and not any(f.get(name) for f in same):
                    self.bundle.notes.append(f"no requested {kind} has a value in {name}")
        for file in self.bundle.files:
            self._mark_titles(file, self._around(self.items[file.ado_id]))
        for file in (f for i in sorted(needed) if (f := self.spec[i])):
            self._mark_titles(file, self.items.values())
            self.bundle.files.append(file)
        return self.bundle


# -- writing ----------------------------------------------------------------------------------


def _same_text(a: str, b: str) -> bool:
    """Equal apart from the revision: ADO raises it for a link or state change too."""
    return _REVISION.sub("", a, count=1) == _REVISION.sub("", b, count=1)


def _ours(text: str, file: ContextFile) -> bool:
    lines = text.split("---\n", 2)[1].splitlines() if text.startswith("---\n") else []
    # ADO can turn a Bug into a Task, which has the same path.
    kinds = ("Bug", "Task") if file.path.startswith(f"{TASK_DIR}/") else (file.kind,)
    templates = tuple(f"template: {TEMPLATES[k].split('@')[0]}@" for k in kinds)
    return f"id: {file.ado_id}" in lines and any(x.startswith(templates) for x in lines)


def check_directories(out: Path) -> None:
    """The directories of the bundle are real ones, so that no file lands outside ``out``."""
    for name in ("", TASK_DIR, "spec", *SPEC_DIRS.values()):
        path = out / name
        if (name and path.is_symlink()) or (path.exists() and not path.is_dir()):
            raise BundleError(f"{path} must be a directory, not a file or a link")


def plan(bundle: Bundle, out: Path, overwrite: bool = False) -> None:
    """Set every file's ``result``, or raise when one of them may not be written.

    A file whose text did not change is left alone, its revision line included. A changed
    file needs ``overwrite``, and a file this tool did not write is never replaced.
    """
    check_directories(out)
    blocked = []
    for file in bundle.files:
        path = out / file.path
        if path.is_symlink():
            raise BundleError(f"{path} is a link; move it away first")
        if not path.exists():
            file.result = "new"
            continue
        try:
            old = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise BundleError(f"{path}: cannot read the existing file ({exc})") from exc
        if not _ours(old, file):
            raise BundleError(f"{path} was not written by ado-context; move it away first")
        file.result = "unchanged" if _same_text(old, file.text) else "changed"
        if file.result == "changed":
            blocked.append(str(path))
    if blocked and not overwrite:
        raise BundleError(f"{', '.join(blocked)} would change; pass --overwrite to replace")


def write(bundle: Bundle, out: Path) -> None:
    """Write the planned files. All are complete on disk before the first one is renamed."""
    staged: list[tuple[str, Path]] = []
    try:
        for file in bundle.files:
            if file.result == "unchanged":
                continue
            path = out / file.path
            path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp = tempfile.mkstemp(prefix=f".{path.stem}.", suffix=".tmp", dir=path.parent)
            staged.append((tmp, path))
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(file.text)
            os.chmod(tmp, 0o644)
        for tmp, path in staged:
            os.replace(tmp, path)
    finally:
        for tmp, _ in staged:
            if os.path.exists(tmp):
                os.unlink(tmp)


def report(bundle: Bundle) -> dict[str, Any]:
    """The run for the bot and the reviewer. Private: it quotes what the rules matched."""
    return {
        "files": [
            {
                "id": f.ado_id,
                "type": f.kind,
                "path": f.path,
                "result": f.result,
                "missing": f.missing,
                "review": f.review,
            }
            for f in bundle.files
        ],
        "refused": {str(i): why for i, why in bundle.refused.items()},
        "notes": list(dict.fromkeys(bundle.notes)),
    }
