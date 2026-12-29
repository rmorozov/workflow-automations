"""Invented work items for the ado-context tests."""

from __future__ import annotations

import json
from pathlib import Path

URL = "https://ado.example.test/Coll"
PARENT = "System.LinkTypes.Hierarchy-Reverse"
RELATED = "System.LinkTypes.Related"
AFFECTS = "Microsoft.VSTS.Common.Affects-Forward"

REPORT = (
    "<div>Seen by <a href='#' data-vss-mention='version:2.0,1'>@Jane Doe</a> twice.</div>"
    "<div><b>Steps to reproduce:</b><br>1. Fill the queue with 64 messages.<br>"
    "2. Send one more.</div>"
    "<div><b>Actual result:</b> the sender gets a <i>general</i> failure.</div>"
    "<div>Expected:</div><div>the &quot;queue full&quot; error, see "
    f'<a href="{URL}/P/_workitems/edit/900">Bug 900: secret title</a>.</div>'
    "<h2>Logs</h2><pre>ipc: send -1\n  retry</pre>"
    '<img src="https://ado.example.test/x.png">'
)


def link(rel: str, target: int) -> dict:
    return {"rel": rel, "url": f"{URL}/_apis/wit/workItems/{target}"}


def item(ado_id: int, kind: str, title: str, relations=(), rev: int = 3, **fields) -> dict:
    names = {
        "System.WorkItemType": kind,
        "System.Title": title,
        "System.Rev": rev,
        "System.TeamProject": "P",
        "System.AreaPath": "P\\IPC",
        "System.AssignedTo": "Jane Doe <jane@example.test>",
        **{k.replace("__", "."): v for k, v in fields.items()},
    }
    return {"id": ado_id, "fields": names, "relations": list(relations)}


def bug(relations=(), **fields) -> dict:
    fields = {
        "Microsoft__VSTS__TCM__ReproSteps": REPORT,
        "Microsoft__VSTS__Build__FoundIn": "5.2.1.118",
        **fields,
    }
    return item(10, "Bug", "Full IPC queue looks broken", relations, rev=14, **fields)


TASK_TEXT = (
    "<p>Count the messages that a full queue refused, asked by "
    "<a href='#' data-vss-mention='version:2.0,1'>@Jane Doe</a>.</p>"
    "<p><b>DoD:</b></p><ul><li>the counter is 1 after one refused send</li></ul>"
)


def task(relations=(), **fields) -> dict:
    fields = {
        "System__Description": TASK_TEXT,
        "Microsoft__VSTS__Scheduling__OriginalEstimate": 16,
        "Microsoft__VSTS__Scheduling__RemainingWork": 7,
        **fields,
    }
    return item(12, "Task", "Count refused messages", relations, rev=5, **fields)


def requirement(relations=(), **fields) -> dict:
    fields = {
        "System__Description": "<p>A sender must see that the queue is full.</p>",
        "Microsoft__VSTS__Common__AcceptanceCriteria": "<ul><li>AC-1: a distinct error</li></ul>",
        **fields,
    }
    return item(20, "Requirement", "IPC queue reports that it is full", relations, **fields)


def story() -> dict:
    return item(
        30, "User Story", "See why a send fails", [link(PARENT, 40)], System__Description="Why."
    )


def feature(**fields) -> dict:
    fields = {"System__Description": "<h1>Need</h1><p>Clear errors.</p>", **fields}
    return item(40, "Feature", "Clear IPC errors", [link(PARENT, 50)], **fields)


def family() -> list[dict]:
    """A Bug that affects a requirement, up to its feature and the grouping Epic."""
    return [
        bug([link(AFFECTS, 20), link(RELATED, 11)]),
        item(11, "Bug", "Other bug"),
        requirement([link(PARENT, 30)]),
        story(),
        feature(),
        item(50, "Epic", "Group"),
    ]


def snapshot(path: Path, items: list[dict], omitted=()) -> Path:
    doc = {
        "schema": "workflow-automations/ado-snapshot",
        "version": 1,
        "producer": "test",
        "roots": [],
        "items": items,
        "omitted": list(omitted),
    }
    path.write_text(json.dumps(doc), encoding="utf-8")
    return path
