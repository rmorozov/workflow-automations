"""Normalized input for cycle-time: work items, Gerrit topics and CI builds.

The input is one JSON object in the shape that the normalized layer will hold once
ingest exists (see docs/specs/cycle-time.md#input-file). Today it is written by hand
for synthetic scenarios. Times are ISO 8601 with an explicit zone and are kept as
integer UTC microseconds. No person names or accounts appear anywhere in the model.
"""

from __future__ import annotations

import datetime as dt
import fnmatch
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

SCHEMA = "workflow-automations/cycle-time-input"
VERSION = 1

STATES = ("Proposed", "Active", "Resolved", "Closed")
CHANGE_EVENTS = ("patchset", "ready", "wip", "vote", "merged", "abandoned", "restored")
BUILD_RESULTS = ("pass", "fail", "infra", "canceled")
# What BuildStream was busy with inside a captured build.
CAPTURE_PHASES = ("build", "fetch", "push", "other")
REVIEW_LABEL = "Code-Review"
TIERS = ("open", "restricted")
# What a Task produces; other work item types have no activity.
ACTIVITIES = ("implementation", "decomposition", "unclassified")
DECOMPOSITION_PREFIX = "[Decomposition]"
# What a work item's ``history`` records (CT-022); ``link`` names another work item.
HISTORY_FIELDS = ("iteration", "tags", "rank", "link")
LINK_ACTIONS = ("added", "removed")
TOPIC_ROLES = ("code", "spec")
# Keys a ``spec_items`` entry may not carry: cycle time stores no requirement text.
SPEC_ITEM_TEXT_KEYS = ("title", "description", "text", "name")
_HEX = frozenset("0123456789abcdef")


class InputError(ValueError):
    """The input file is not a valid cycle-time input."""


@dataclass(frozen=True)
class StateEntry:
    rev: int
    state: str
    at: int


@dataclass(frozen=True)
class HistoryChange:
    """One change to a work item's iteration, tags, rank or links, from ADO."""

    rev: int
    at: int
    field: str
    # iteration: the new path; rank: the new value (None when cleared).
    value: str | int | float | None = None
    # tags: what this revision added and removed.
    added: tuple[str, ...] = ()
    removed: tuple[str, ...] = ()
    # link: added or removed, the link type and the other work item.
    action: str | None = None
    rel: str | None = None
    target: int | None = None


@dataclass(frozen=True)
class ItemHistory:
    created_at: int | None
    changes: tuple[HistoryChange, ...] = ()


@dataclass(frozen=True)
class SpecItem:
    """A Requirement, User Story, Feature or goal: no title and no text, by design."""

    id: int
    type: str
    history: ItemHistory | None = None
    uid: str | None = None
    origin_at: int | None = None
    origin_kind: str | None = None


@dataclass(frozen=True)
class WorkItem:
    id: int
    type: str
    team: str
    # May hold restricted text: outputs use public_title, and repr leaves it out.
    title: str = field(repr=False)
    states: tuple[StateEntry, ...]
    tier: str = "restricted"
    # A Bug linked to an SRS is verified on a nightly before it is closed.
    srs_linked: bool = False
    # Iteration, tags, rank and link changes; None when the input has none (CT-022).
    history: ItemHistory | None = None

    @property
    def public_title(self) -> str:
        """The title when the item's disclosure tier is open, else an empty string."""
        return self.title if self.tier == "open" else ""

    def activity(self, has_topic: bool, prefix: str = DECOMPOSITION_PREFIX) -> str | None:
        """What kind of work a Task is, or None for any other type.

        The title prefix wins over a topic, whatever its case. It is only a convention, so
        a Task with neither is unclassified rather than guessed.
        """
        if self.type != "Task":
            return None
        if self.title.lstrip().casefold().startswith(prefix.lstrip().casefold()):
            return "decomposition"
        return "implementation" if has_topic else "unclassified"


@dataclass(frozen=True)
class ChangeEvent:
    at: int
    kind: str
    change: int
    patchset: int | None = None
    wip: bool = False
    value: int | None = None
    keeps_votes: bool = False
    reviewer: str | None = None
    label: str = REVIEW_LABEL
    # The commit that landed, on a ``merged`` event.
    commit: str | None = None


@dataclass(frozen=True)
class LabelRules:
    """CI labels a change needs before it can be submitted.

    Every repo needs ``mandatory``; each ``extra`` entry adds labels for a repo and a
    branch pattern (fnmatch, so ``release/*`` matches every release branch).
    """

    mandatory: tuple[str, ...]
    extra: tuple[tuple[str, str, tuple[str, ...]], ...] = ()

    def required(self, repo: str, branch: str) -> frozenset[str]:
        labels = set(self.mandatory)
        for rule_repo, pattern, extra in self.extra:
            if rule_repo == repo and fnmatch.fnmatchcase(branch, pattern):
                labels.update(extra)
        return frozenset(labels)


@dataclass(frozen=True)
class Change:
    number: int
    repo: str
    events: tuple[ChangeEvent, ...]
    branch: str = ""
    # The change whose merged commit this change's commit message reverts.
    reverts: int | None = None
    # Gerrit's Change-Id, which a cherry-pick keeps: pairs it with the change it came from.
    change_id: str | None = None


@dataclass(frozen=True)
class Capture:
    """One BuildStream run inside a build. ``phases`` (kind, start, end) partition it;
    ``facts`` are the optional counts and settings shown with it."""

    path: str
    start: int
    end: int
    phases: tuple[tuple[str, int, int], ...]
    longest: tuple[tuple[str, float], ...]
    facts: dict[str, Any]


@dataclass(frozen=True)
class Build:
    id: int
    topic: str
    queued_at: int
    started_at: int | None
    finished_at: int | None
    result: str | None
    # change number -> patchset number the build tested; None when the source lacks it
    tested: dict[int, int] | None = None
    # CI labels the build votes on; None when unknown, and then it may set any label
    labels: frozenset[str] | None = None
    # bga's captures of the BuildStream runs in this build; no span rule reads them
    captures: tuple[Capture, ...] = ()

    def may_set(self, labels: frozenset[str]) -> bool:
        return self.labels is None or bool(self.labels & labels)


@dataclass(frozen=True)
class Nightly:
    """A nightly build and what its manifest says it contains.

    A change in neither set is known to be missing from the nightly.
    """

    id: int
    finished_at: int | None
    result: str | None
    changes: frozenset[int]
    unknown: frozenset[int] = frozenset()
    # False when the input gives no `changes`: a run that failed before it built anything.
    built: bool = True

    @property
    def usable(self) -> bool:
        """Whether a test engineer can verify a Bug on it: failed checks don't prevent that."""
        return self.result == "pass" or (self.result == "fail" and self.built)


@dataclass(frozen=True)
class Topic:
    id: str
    name: str
    wi_ids: tuple[int, ...]
    changes: tuple[Change, ...]
    builds: tuple[Build, ...] = ()
    # ``spec``: a change to a specification repo. It names its SRS (by ADO ID, or by uid
    # when the SRS has no ADO ID yet) and is never part of a Task's or Bug's cycle.
    role: str = "code"
    srs_ids: tuple[int, ...] = ()
    srs_uids: tuple[str, ...] = ()


@dataclass
class Input:
    as_of: int
    work_items: dict[int, WorkItem]
    topics: dict[str, Topic]
    warnings: list[str] = field(default_factory=list)
    # Observation cutoff per work item: the as_of of the file it came from.
    cutoffs: dict[int, int] = field(default_factory=dict)
    # Required CI labels of this file; None means the CI verdict comes from builds.
    labels: LabelRules | None = None
    # Label rules per work item: those of the file it came from.
    item_labels: dict[int, LabelRules | None] = field(default_factory=dict)
    # Nightlies of this file; None means it has no nightly data, () that none ran.
    nightlies: tuple[Nightly, ...] | None = None
    # Nightlies per work item: those of the file it came from.
    item_nightlies: dict[int, tuple[Nightly, ...] | None] = field(default_factory=dict)
    # SRS, BRQ and goals with their ADO history (CT-022); no title, no text.
    spec_items: dict[int, SpecItem] = field(default_factory=dict)

    def cutoff(self, wi_id: int) -> int:
        return self.cutoffs.get(wi_id, self.as_of)

    def label_rules(self, wi_id: int) -> LabelRules | None:
        return self.item_labels.get(wi_id, self.labels)

    def nightlies_of(self, wi_id: int) -> tuple[Nightly, ...] | None:
        return self.item_nightlies.get(wi_id, self.nightlies)

    def topics_of(self, wi_id: int) -> list[Topic]:
        """The code topics that link the work item; a spec topic never counts."""
        return [t for t in self.topics.values() if wi_id in t.wi_ids and t.role == "code"]


SECOND = 1_000_000  # times are integer microseconds since the epoch, UTC
_EPOCH = dt.datetime(1970, 1, 1, tzinfo=dt.UTC)
_US = dt.timedelta(microseconds=1)


def parse_time(value: Any, where: str) -> int:
    """ISO 8601 with a zone → integer microseconds, so sub-second order survives."""
    if not isinstance(value, str):
        raise InputError(f"{where}: time must be an ISO 8601 string")
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError as exc:
        raise InputError(f"{where}: {value!r} is not ISO 8601") from exc
    if parsed.tzinfo is None:
        raise InputError(f"{where}: {value!r} has no time zone")
    return (parsed - _EPOCH) // _US


def format_time(us: int) -> str:
    moment = _EPOCH + us * _US
    if us % SECOND:
        return moment.strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def _int(value: Any, where: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise InputError(f"{where}: must be an integer")
    return value


def _opt_time(raw: dict, key: str, where: str) -> int | None:
    return None if raw.get(key) is None else parse_time(raw[key], f"{where}.{key}")


def _obj(raw: Any, where: str) -> dict:
    if not isinstance(raw, dict):
        raise InputError(f"{where}: must be an object")
    return raw


def _items(raw: dict, key: str, where: str) -> list:
    value = raw.get(key)
    if value is None:
        return []
    if not isinstance(value, list):
        raise InputError(f"{where}.{key}: must be a list")
    return value


def _work_item(raw: Any, where: str) -> WorkItem:
    _obj(raw, where)
    wi_id = _int(raw.get("id"), f"{where}.id")
    states = []
    for i, entry in enumerate(_items(raw, "states", where)):
        at = f"{where}.states[{i}]"
        _obj(entry, at)
        if entry.get("state") not in STATES:
            raise InputError(f"{at}.state: must be one of {', '.join(STATES)}")
        states.append(
            StateEntry(
                _int(entry.get("rev"), f"{at}.rev"),
                entry["state"],
                parse_time(entry.get("at"), f"{at}.at"),
            )
        )
    if not states:
        raise InputError(f"{where}.states: needs at least one entry")
    states.sort(key=lambda s: s.rev)  # ADO revision order, not timestamps
    if len({s.rev for s in states}) != len(states):
        raise InputError(f"{where}.states: revision numbers repeat")
    tier = raw.get("tier")
    if tier is None:
        tier = "restricted"  # an unknown tier must not disclose the title
    elif tier not in TIERS:
        raise InputError(f"{where}.tier: must be one of {', '.join(TIERS)}")
    history = _history(raw.get("history"), f"{where}.history")
    srs_linked = raw.get("srs_linked")
    if srs_linked is None:
        srs_linked = False
    elif not isinstance(srs_linked, bool):
        raise InputError(f"{where}.srs_linked: must be true or false")
    return WorkItem(
        id=wi_id,
        type=str(raw.get("type", "Task")),
        team=str(raw.get("team", "")),
        title=str(raw.get("title", "")),
        states=tuple(states),
        tier=tier,
        srs_linked=srs_linked,
        history=history,
    )


def _opt_str(raw: dict, key: str, where: str) -> str | None:
    value = raw.get(key)
    if value is not None and not isinstance(value, str):
        raise InputError(f"{where}.{key}: must be a string")
    return value


def _tag_list(raw: dict, key: str, where: str) -> tuple[str, ...]:
    value = raw.get(key)
    if value is None:
        return ()
    if not isinstance(value, list) or not all(isinstance(x, str) and x for x in value):
        raise InputError(f"{where}.{key}: must be a list of tags")
    return tuple(value)


def _history(raw: Any, where: str) -> ItemHistory | None:
    if raw is None:
        return None
    _obj(raw, where)
    created = _opt_time(raw, "created_at", where)
    changes = []
    for i, entry in enumerate(_items(raw, "changes", where)):
        at = f"{where}.changes[{i}]"
        _obj(entry, at)
        kind = entry.get("field")
        if kind not in HISTORY_FIELDS:
            raise InputError(f"{at}.field: must be one of {', '.join(HISTORY_FIELDS)}")
        change = HistoryChange(
            rev=_int(entry.get("rev"), f"{at}.rev"),
            at=parse_time(entry.get("at"), f"{at}.at"),
            field=kind,
        )
        if kind == "iteration":
            change = _replace(change, value=_opt_str(entry, "value", at))
        elif kind == "rank":
            value = entry.get("value")
            if value is not None and (
                isinstance(value, bool) or not isinstance(value, int | float)
            ):
                raise InputError(f"{at}.value: a rank must be a number or null")
            change = _replace(change, value=value)
        elif kind == "tags":
            change = _replace(
                change, added=_tag_list(entry, "added", at), removed=_tag_list(entry, "removed", at)
            )
        else:
            if entry.get("action") not in LINK_ACTIONS:
                raise InputError(f"{at}.action: must be one of {', '.join(LINK_ACTIONS)}")
            change = _replace(
                change,
                action=entry["action"],
                rel=_opt_str(entry, "rel", at),
                target=_int(entry.get("target"), f"{at}.target"),
            )
        changes.append(change)
    # ADO revision order; a stable sort keeps a revision's own order.
    changes.sort(key=lambda c: c.rev)
    return ItemHistory(created, tuple(changes))


def _spec_item(raw: Any, where: str) -> SpecItem:
    _obj(raw, where)
    text = [k for k in SPEC_ITEM_TEXT_KEYS if k in raw]
    if text:
        raise InputError(
            f"{where}: {', '.join(text)} not allowed; cycle time stores no requirement text"
        )
    item_type = raw.get("type")
    if not isinstance(item_type, str) or not item_type:
        raise InputError(f"{where}.type: must be a non-empty string")
    uid = _opt_str(raw, "uid", where)
    return SpecItem(
        id=_int(raw.get("id"), f"{where}.id"),
        type=item_type,
        history=_history(raw.get("history"), f"{where}.history"),
        uid=uid or None,
        origin_at=_opt_time(raw, "origin_at", where),
        origin_kind=_opt_str(raw, "origin_kind", where),
    )


def _replace(change: HistoryChange, **values: Any) -> HistoryChange:
    return HistoryChange(**{**change.__dict__, **values})


def _change(raw: Any, where: str) -> Change:
    _obj(raw, where)
    number = _int(raw.get("number"), f"{where}.number")
    events = []
    for i, event in enumerate(_items(raw, "events", where)):
        at = f"{where}.events[{i}]"
        _obj(event, at)
        reviewer = event.get("reviewer")
        if reviewer is not None and not isinstance(reviewer, str):
            raise InputError(f"{at}.reviewer: must be a string (a pseudonymous key)")
        label = event.get("label", REVIEW_LABEL)
        if not isinstance(label, str) or not label:
            raise InputError(f"{at}.label: must be a non-empty string")
        kind = event.get("kind")
        if kind not in CHANGE_EVENTS:
            raise InputError(f"{at}.kind: must be one of {', '.join(CHANGE_EVENTS)}")
        commit = event.get("commit")
        if commit is not None and (
            kind != "merged"
            or not isinstance(commit, str)
            or not 7 <= len(commit) <= 64
            or not set(commit) <= _HEX
        ):
            raise InputError(f"{at}.commit: only on a merged event, as a lowercase hex hash")
        value = event.get("value")
        if kind == "vote":
            value = _int(value, f"{at}.value")
            if not -2 <= value <= 2:
                raise InputError(f"{at}.value: votes are -2..2")
        events.append(
            ChangeEvent(
                at=parse_time(event.get("at"), f"{at}.at"),
                kind=kind,
                change=number,
                patchset=None
                if event.get("patchset") is None
                else _int(event["patchset"], f"{at}.patchset"),
                wip=bool(event.get("wip", False)),
                value=value,
                keeps_votes=bool(event.get("keeps_votes", False)),
                reviewer=reviewer,
                label=label,
                commit=commit,
            )
        )
    events.sort(key=lambda e: e.at)  # stable: same-second events keep file order
    reverts = raw.get("reverts")
    change_id = raw.get("change_id")
    if change_id is not None and (not isinstance(change_id, str) or not change_id):
        raise InputError(f"{where}.change_id: must be a non-empty string")
    return Change(
        number,
        str(raw.get("repo", "")),
        tuple(events),
        str(raw.get("branch", "")),
        None if reverts is None else _int(reverts, f"{where}.reverts"),
        change_id,
    )


def _strings(raw: Any, where: str) -> tuple[str, ...]:
    if not isinstance(raw, list) or not all(isinstance(x, str) and x for x in raw):
        raise InputError(f"{where}: must be a list of label names")
    return tuple(raw)


def _labels(raw: Any) -> LabelRules | None:
    if raw is None:
        return None
    _obj(raw, "labels")
    mandatory = _strings(raw.get("mandatory"), "labels.mandatory")
    extra = []
    for i, rule in enumerate(_items(raw, "extra", "labels")):
        where = f"labels.extra[{i}]"
        _obj(rule, where)
        for key in ("repo", "branch"):
            if not isinstance(rule.get(key), str):
                raise InputError(f"{where}.{key}: must be a string")
        extra.append(
            (rule["repo"], rule["branch"], _strings(rule.get("labels"), where + ".labels"))
        )
    return LabelRules(mandatory, tuple(extra))


def _tested(raw: Any, where: str) -> dict[int, int] | None:
    if raw is None:
        return None
    if not isinstance(raw, dict) or not raw:
        raise InputError(f"{where}: must map change numbers to patchset numbers")
    tested = {}
    for key, value in raw.items():
        if not str(key).isdecimal():
            raise InputError(f"{where}: {key!r} is not a change number")
        tested[int(key)] = _int(value, f"{where}.{key}")
    return tested


def _seconds(value: Any, where: str) -> float:
    if type(value) not in (int, float) or not 0 <= value < float("inf"):
        raise InputError(f"{where}: must be a number of seconds, 0 or more")
    return value


def _capture(raw: Any, where: str) -> Capture:
    _obj(raw, where)
    path = _opt_str(raw, "path", where)
    if not path:
        raise InputError(f"{where}.path: must be a string")
    start = parse_time(raw.get("started_at"), f"{where}.started_at")
    end = parse_time(raw.get("finished_at"), f"{where}.finished_at")
    phases = []
    at = start
    for i, phase in enumerate(_items(raw, "phases", where)):
        here = f"{where}.phases[{i}]"
        _obj(phase, here)
        if phase.get("kind") not in CAPTURE_PHASES:
            raise InputError(f"{here}.kind: must be one of {', '.join(CAPTURE_PHASES)}")
        since = parse_time(phase.get("started_at"), f"{here}.started_at")
        until = parse_time(phase.get("finished_at"), f"{here}.finished_at")
        if since != at or until <= since:
            raise InputError(f"{here}: phases must follow each other without a gap")
        phases.append((phase["kind"], since, until))
        at = until
    if end <= start or at != end:
        raise InputError(f"{where}: phases must run from started_at to finished_at")
    longest = []
    for i, entry in enumerate(_items(raw, "longest", where)):
        here = f"{where}.longest[{i}]"
        _obj(entry, here)
        if not isinstance(entry.get("element"), str):
            raise InputError(f"{here}.element: must be a string")
        longest.append((entry["element"], _seconds(entry.get("duration_s"), f"{here}.duration_s")))
    facts: dict[str, Any] = {}
    for key in ("built", "cached", "failed"):
        if raw.get(key) is not None:
            facts[key] = _int(raw[key], f"{where}.{key}")
    if raw.get("interrupted") is not None:
        if not isinstance(raw["interrupted"], bool):
            raise InputError(f"{where}.interrupted: must be true or false")
        facts["interrupted"] = raw["interrupted"]
    if raw.get("queue_wait_s") is not None:
        facts["queue_wait_s"] = _seconds(raw["queue_wait_s"], f"{where}.queue_wait_s")
    for key in ("build_class", "jobserver"):
        value = _opt_str(raw, key, where)
        if value is not None:
            facts[key] = value
    return Capture(path, start, end, tuple(phases), tuple(longest), facts)


def _build(raw: Any, where: str, topic: str) -> Build:
    _obj(raw, where)
    result = raw.get("result")
    if result is not None and result not in BUILD_RESULTS:
        raise InputError(f"{where}.result: must be one of {', '.join(BUILD_RESULTS)}")
    build = Build(
        id=_int(raw.get("id"), f"{where}.id"),
        topic=topic,
        queued_at=parse_time(raw.get("queued_at"), f"{where}.queued_at"),
        started_at=_opt_time(raw, "started_at", where),
        finished_at=_opt_time(raw, "finished_at", where),
        result=result,
        tested=_tested(raw.get("tested"), f"{where}.tested"),
        labels=None
        if raw.get("labels") is None
        else frozenset(_strings(raw["labels"], f"{where}.labels")),
        captures=tuple(
            _capture(entry, f"{where}.captures[{i}]")
            for i, entry in enumerate(_items(raw, "captures", where))
        ),
    )
    times = [t for t in (build.queued_at, build.started_at, build.finished_at) if t is not None]
    if times != sorted(times):
        raise InputError(f"{where}: queued_at <= started_at <= finished_at must hold")
    if build.finished_at is not None and result is None:
        raise InputError(f"{where}.result: a finished build needs a result")
    return build


def _nightlies(data: dict) -> tuple[Nightly, ...] | None:
    if data.get("nightlies") is None:
        return None
    nightlies = []
    for i, raw in enumerate(_items(data, "nightlies", "input")):
        where = f"nightlies[{i}]"
        _obj(raw, where)
        result = raw.get("result")
        if result is not None and result not in BUILD_RESULTS:
            raise InputError(f"{where}.result: must be one of {', '.join(BUILD_RESULTS)}")
        sets = {
            key: frozenset(_int(n, f"{where}.{key}") for n in _items(raw, key, where))
            for key in ("changes", "unknown")
        }
        if sets["changes"] & sets["unknown"]:
            raise InputError(f"{where}: a change can't be both in changes and unknown")
        nightly = Nightly(
            id=_int(raw.get("id"), f"{where}.id"),
            finished_at=_opt_time(raw, "finished_at", where),
            result=result,
            built=raw.get("changes") is not None,
            **sets,
        )
        if (nightly.finished_at is None) != (result is None):
            raise InputError(f"{where}: finished_at and result go together")
        if result == "pass" and raw.get("changes") is None:
            # An unread manifest must not pass for one that contains nothing.
            raise InputError(f"{where}.changes: a pass nightly needs a list (it may be empty)")
        if result == "fail" and sets["unknown"] and not nightly.built:
            raise InputError(f"{where}.changes: a fail nightly with unknown needs a list too")
        nightlies.append(nightly)
    if len({n.id for n in nightlies}) != len(nightlies):
        raise InputError("nightlies: ids repeat")
    return tuple(nightlies)


def load(data: dict) -> Input:
    """Validate one input object; refuses another schema or version."""
    if not isinstance(data, dict) or data.get("schema") != SCHEMA:
        raise InputError(f"schema must be {SCHEMA!r}")
    if data.get("version") != VERSION:
        raise InputError(f"version must be {VERSION}")
    as_of = parse_time(data.get("as_of"), "as_of")
    work_items: dict[int, WorkItem] = {}
    for i, raw in enumerate(_items(data, "work_items", "input")):
        item = _work_item(raw, f"work_items[{i}]")
        if item.id in work_items:
            raise InputError(f"work_items[{i}].id: {item.id} is listed twice")
        work_items[item.id] = item
    spec_items: dict[int, SpecItem] = {}
    for i, raw in enumerate(_items(data, "spec_items", "input")):
        spec = _spec_item(raw, f"spec_items[{i}]")
        if spec.id in spec_items or spec.id in work_items:
            raise InputError(f"spec_items[{i}].id: {spec.id} is listed twice")
        spec_items[spec.id] = spec
    topics: dict[str, Topic] = {}
    warnings: list[str] = []
    outside: dict[int, str] = {}  # work item not in the input -> a topic that links it
    for i, raw in enumerate(_items(data, "topics", "input")):
        where = f"topics[{i}]"
        _obj(raw, where)
        topic_id = raw.get("id")
        if not isinstance(topic_id, str) or not topic_id:
            raise InputError(f"{where}.id: must be a non-empty string")
        if topic_id in topics:
            raise InputError(f"{where}.id: {topic_id!r} is listed twice")
        wi_ids = tuple(_int(w, f"{where}.wi_ids") for w in _items(raw, "wi_ids", where))
        for wi_id in wi_ids:
            if wi_id not in work_items and wi_id not in spec_items:
                outside.setdefault(wi_id, topic_id)
        changes = tuple(
            _change(c, f"{where}.changes[{j}]") for j, c in enumerate(_items(raw, "changes", where))
        )
        builds = tuple(
            _build(b, f"{where}.builds[{j}]", topic_id)
            for j, b in enumerate(_items(raw, "builds", where))
        )
        role = raw.get("role", "code")
        if role not in TOPIC_ROLES:
            raise InputError(f"{where}.role: must be one of {', '.join(TOPIC_ROLES)}")
        srs_ids: list[int] = []
        srs_uids: list[str] = []
        for j, ref in enumerate(_items(raw, "srs", where)):
            at = f"{where}.srs[{j}]"
            _obj(ref, at)
            if ("id" in ref) == ("uid" in ref):
                raise InputError(f"{at}: needs exactly one of id and uid")
            if "id" in ref:
                srs_ids.append(_int(ref["id"], f"{at}.id"))
            elif not isinstance(ref["uid"], str) or not ref["uid"]:
                raise InputError(f"{at}.uid: must be a non-empty string")
            else:
                srs_uids.append(ref["uid"])
        if role == "code" and (srs_ids or srs_uids):
            raise InputError(f"{where}.srs: only a spec topic names SRS")
        topics[topic_id] = Topic(
            topic_id,
            str(raw.get("name", topic_id)),
            wi_ids,
            changes,
            builds,
            role,
            tuple(srs_ids),
            tuple(srs_uids),
        )
    if outside:  # normal for reviews from before the first listed work item
        wi_id, topic_id = next(iter(outside.items()))
        warnings.append(
            f"{len(outside)} work items that topics link are not in the input,"
            f" such as {wi_id} (topic {topic_id!r})"
        )
    return Input(
        as_of,
        work_items,
        topics,
        warnings,
        {wi_id: as_of for wi_id in work_items},
        _labels(data.get("labels")),
        nightlies=_nightlies(data),
        spec_items=spec_items,
    )


def merge(inputs: list[Input]) -> Input:
    """Combine several input files; IDs must not collide.

    Each work item keeps the cutoff, the CI label rules and the nightlies of its own file,
    so adding a later snapshot never extends an open item's last span, and files with and
    without label rules can be combined. ``as_of`` is the latest cutoff.
    """
    merged = Input(max(i.as_of for i in inputs), {}, {})
    work_ids = {w for part in inputs for w in part.work_items}
    spec_ids = {s for part in inputs for s in part.spec_items}
    if work_ids & spec_ids:
        both = ", ".join(map(str, sorted(work_ids & spec_ids)))
        raise InputError(f"IDs {both} are work items in one input and spec items in another")
    for part in inputs:
        for wi_id, item in part.work_items.items():
            if wi_id in merged.work_items:
                raise InputError(f"work item {wi_id} appears in more than one input")
            merged.work_items[wi_id] = item
            merged.cutoffs[wi_id] = part.cutoff(wi_id)
            merged.item_labels[wi_id] = part.label_rules(wi_id)
            merged.item_nightlies[wi_id] = part.nightlies_of(wi_id)
        for topic_id, topic in part.topics.items():
            if topic_id in merged.topics:
                raise InputError(f"topic {topic_id!r} appears in more than one input")
            merged.topics[topic_id] = topic
        for spec_id, spec in part.spec_items.items():
            # Normalizer outputs of one store all carry its spec items: equal is fine.
            if merged.spec_items.get(spec_id, spec) != spec:
                raise InputError(f"spec item {spec_id} differs between inputs")
            merged.spec_items[spec_id] = spec
        merged.warnings.extend(part.warnings)
    return merged


def read(path: Path) -> Input:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise InputError(f"{path}: not JSON ({exc})") from exc
    try:
        return load(data)
    except InputError as exc:
        raise InputError(f"{path}: {exc}") from exc
