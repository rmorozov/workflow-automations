"""Release view of value shipped per period (CT-019).

The design is docs/specs/value-stream.md#release-metrics; the command is described in
docs/specs/cycle-time.md#release-view. The unit is one BRQ (a Feature) of one release.

- **Sets** are fixed at the planning date from the BRQs' ADO history (CT-022): a BRQ is
  planned when it is in the release iteration then. Later moves never change a
  denominator: a planned BRQ moved out is spill-over, one moved in is a late addition.
- **Shipped** comes from the containment table of ``cycle-time contain`` (CT-016) through the
  SRS of each BRQ in the execution view: a BRQ is shipped when every SRS in scope at the
  cut-off is in the release, partial when some are, missed when none is, unknown when an
  unknown containment would decide it.
- **Ranks** are ordinal: items are counted in a set, never added up.

Assumptions, each kept only here or in ``release_tail``:

- Only Task changes decide whether an SRS shipped (``release_tail.RELEASE_CODE_TYPES``).
- A cherry-pick keeps its trunk change's Change-Id; that is how the two are paired
  (``_srs_verdict``).
- "Shipped" means every SRS of the BRQ that existed at the cut-off is in the release.

Missing or changed evidence may make a result unknown, never better: a Task without code, an
unfinished one or one that the input lacks leaves its SRS unknown until a person lists it in
``no_code_ids``, and an SRS moved to another BRQ after planning still counts for the first.

No title, spec number or person reaches any output; BRQs, SRS and goals appear by ADO ID.
"""

from __future__ import annotations

import csv
import io
import json
from collections import defaultdict
from dataclasses import dataclass, field, replace
from functools import cached_property
from pathlib import Path

from workflow_automations.cycle_time import events as stage_events
from workflow_automations.cycle_time import release_tail, srs
from workflow_automations.cycle_time.execution_view import SRS_TYPE, ExecutionView
from workflow_automations.cycle_time.execution_view import SpecItem as ViewSpecItem
from workflow_automations.cycle_time.model import (
    DECOMPOSITION_PREFIX,
    SECOND,
    Change,
    Input,
    InputError,
    ItemHistory,
    format_time,
    parse_time,
)
from workflow_automations.cycle_time.report import percentile
from workflow_automations.cycle_time.spans import AUTHOR_KINDS, compute

CONFIG_SCHEMA = "workflow-automations/cycle-time-release-config"
CONFIG_VERSION = 1
BRQ_TYPE = "Feature"  # value-stream.md: the BRQ is the Feature
RANK_ORDERS = ("lowest_first", "highest_first")
TOPS = (10, 25, 50)
# BRQ states, and the order the counts are printed in.
SHIPPED, PARTIAL, MISSED, UNKNOWN = "shipped", "partial", "missed", "unknown"
BRQ_STATES = (SHIPPED, PARTIAL, MISSED, UNKNOWN)
# SRS states: in the release, not in it, or unknown.
IN, NOT_IN = "in", "not_in"
# Author-time categories, in precedence order: a span counts in the first that applies.
CATEGORIES = ("must_must", "goal_aligned", "critical_fix", "other")
PLANNED, LATE = "planned", "late"
# must_must column: tagged (or listed) and planned at the planning date, or marked or moved
# in after it.
AT_PLANNING, AFTER_PLANNING = "planning", "after_planning"
DONE = "done"  # stage at the cut-off of a BRQ whose every SRS has no open stage
NO_SRS = "no_srs"
PARENT = "System.LinkTypes.Hierarchy-Reverse"
CHILD = "System.LinkTypes.Hierarchy-Forward"
# Why an SRS needs a person, in the words of the report.
REASONS = {
    "no_code": "Closed, but no code is linked",
    "open_task": "not Closed by the release",
    "code_elsewhere": "has code on another line or an untracked branch that didn't come here",
    "open_change": "has a change that is neither merged nor abandoned",
    "reverted": "its change was reverted in this release",
    "task_not_in_input": "not in the input as a Task",
    "child_unknown": "a child of the SRS that the input lacks, so its type isn't known",
    "task_unlinked": "was linked to the SRS at the cut-off and is not now",
    "pick_not_paired": "a trunk change missed the line, and no cherry-pick has its Change-Id",
    "not_in_view": "the SRS is no longer in the execution view",
}

_REQUIRED = (
    "release_iteration",
    "line",
    "lines",
    "trunk",
    "planning_date",
    "cutoff",
    "release_date",
)
_OPTIONAL = (
    "must_must_tag",
    "must_must_ids",
    "no_code_ids",
    "critical_fix_tag",
    "previous_line",
    "goal_link_type",
    "rank_order",
    "release_iteration_roots",
)


class ConfigError(InputError):
    """The release config file is not readable."""


@dataclass(frozen=True)
class Config:
    iteration: str  # the release iteration, as given
    line: str  # the release line's name in the containment table
    trunk: str  # the trunk branch, as in the containment config
    planning: int
    cutoff: int
    release: int
    must_must_tag: str | None = None
    # Instead of the tag, for a release planned before anybody set it.
    must_must_ids: tuple[int, ...] = ()
    # Tasks and SRS that a person checked: nothing of theirs is missing although no code is linked.
    no_code_ids: tuple[int, ...] = ()
    critical_fix_tag: str | None = None
    previous_line: str | None = None
    goal_link_type: str | None = None
    rank_order: str = "lowest_first"
    # The majors in release order, as in the containment config; holds ``line``.
    lines: tuple[str, ...] = ()
    # Release iteration roots for the stage at the cut-off (L1); default: the iteration.
    stage_roots: tuple[str, ...] = ()

    @property
    def has_must_must(self) -> bool:
        return bool(self.must_must_tag or self.must_must_ids)

    @property
    def release_iteration(self) -> srs.Config:
        """An iteration path is in the release when it is the iteration or under it."""
        return srs.Config((_path(self.iteration),))

    @property
    def stages(self) -> srs.Config:
        """Release iteration roots for the stages at the cut-off (where L1 ends)."""
        if not self.stage_roots:
            return self.release_iteration
        return srs.Config(tuple(_path(r) for r in self.stage_roots))


def _path(value: str) -> str:
    """ADO paths ignore case and use backslashes; accept slashes too (as ``srs``)."""
    return value.replace("/", "\\").strip("\\").casefold()


def _text(raw: dict, key: str, where: str, required: bool) -> str | None:
    value = raw.get(key)
    if value is None and not required:
        return None
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{where}: {key} must be a non-empty string")
    return value.strip()


def _id_list(raw: dict, key: str, where: str) -> list[int] | None:
    value = raw.get(key)
    if value is not None and (
        not isinstance(value, list)
        or not value
        or not all(type(i) is int and i > 0 for i in value)
        or len(set(value)) != len(value)
    ):
        raise ConfigError(f"{where}: {key} must be a non-empty list of IDs, each once")
    return value


def read_config(path: Path) -> Config:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"{path}: no such config file") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path}: not JSON") from exc
    if not isinstance(raw, dict) or raw.get("schema") != CONFIG_SCHEMA:
        raise ConfigError(f"{path}: schema must be {CONFIG_SCHEMA!r}")
    if type(raw.get("version")) is not int or raw["version"] != CONFIG_VERSION:
        raise ConfigError(f"{path}: version must be {CONFIG_VERSION}")
    if "critical_fix_field" in raw:
        raise ConfigError(
            f"{path}: critical_fix_field is not supported yet: the input carries no field "
            "history but tags; use critical_fix_tag"
        )
    unknown = sorted(set(raw) - {"schema", "version", *_REQUIRED, *_OPTIONAL})
    if unknown:
        raise ConfigError(f"{path}: unknown keys {', '.join(unknown)}")
    where = str(path)
    times = {}
    for key in ("planning_date", "cutoff", "release_date"):
        if key not in raw:
            raise ConfigError(f"{where}: {key} is required")
        try:
            times[key] = parse_time(raw[key], f"{where}: {key}")
        except InputError as exc:
            raise ConfigError(f"{where}: {key} must be an ISO 8601 time with a zone") from exc
    if not times["planning_date"] <= times["cutoff"] <= times["release_date"]:
        raise ConfigError(f"{where}: needs planning_date <= cutoff <= release_date")
    order = raw.get("rank_order", "lowest_first")
    if order not in RANK_ORDERS:
        raise ConfigError(f"{where}: rank_order must be one of {', '.join(RANK_ORDERS)}")
    roots = raw.get("release_iteration_roots")
    if roots is not None and (
        not isinstance(roots, list)
        or not roots
        or not all(isinstance(r, str) and r.strip("\\/ ") for r in roots)
    ):
        raise ConfigError(f"{where}: release_iteration_roots must be a non-empty list of paths")
    iteration = _text(raw, "release_iteration", where, True)
    assert iteration is not None
    if not iteration.strip("\\/ "):
        raise ConfigError(f"{where}: release_iteration must be a path")
    line, trunk = _text(raw, "line", where, True), _text(raw, "trunk", where, True)
    assert line is not None and trunk is not None
    lines = raw.get("lines")
    if (
        not isinstance(lines, list)
        or not all(isinstance(x, str) and x.strip() for x in lines)
        or len({x.strip() for x in lines}) != len(lines)
        or line not in [x.strip() for x in lines]
    ):
        raise ConfigError(
            f"{where}: lines must list the majors in release order, each once, with line"
        )
    lines = [x.strip() for x in lines]
    previous = _text(raw, "previous_line", where, False)
    if previous is not None and (
        previous not in lines or lines.index(previous) >= lines.index(line)
    ):
        raise ConfigError(f"{where}: previous_line must be in lines, before line")
    listed, no_code = _id_list(raw, "must_must_ids", where), _id_list(raw, "no_code_ids", where)
    if listed is not None and raw.get("must_must_tag") is not None:
        raise ConfigError(f"{where}: give must_must_tag or must_must_ids, not both")
    return Config(
        iteration=iteration,
        line=line,
        trunk=trunk,
        planning=times["planning_date"],
        cutoff=times["cutoff"],
        release=times["release_date"],
        must_must_tag=_text(raw, "must_must_tag", where, False),
        must_must_ids=tuple(listed or ()),
        no_code_ids=tuple(no_code or ()),
        critical_fix_tag=_text(raw, "critical_fix_tag", where, False),
        previous_line=previous,
        goal_link_type=_text(raw, "goal_link_type", where, False),
        rank_order=order,
        lines=tuple(lines),
        stage_roots=tuple(roots or ()),
    )


# --- ADO history at a moment ------------------------------------------------------------


def _changes(history: ItemHistory | None, kind: str, until: int):
    if history is None:
        return []
    return [c for c in history.changes if c.field == kind and c.at <= until]


def iteration_at(history: ItemHistory | None, at: int) -> str | None:
    found = _changes(history, "iteration", at)
    return found[-1].value if found else None  # type: ignore[return-value]


def tags_at(history: ItemHistory | None, at: int) -> set[str]:
    """Tags held at ``at``, casefolded: ADO tags ignore case."""
    held: set[str] = set()
    for change in _changes(history, "tags", at):
        held.difference_update(t.casefold() for t in change.removed)
        held.update(t.casefold() for t in change.added)
    return held


def rank_at(history: ItemHistory | None, at: int) -> float | None:
    """The rank field's value at ``at``; zero, like no value, is unranked."""
    found = _changes(history, "rank", at)
    value = found[-1].value if found else None
    if value is None or value == 0 or isinstance(value, str):
        return None
    return float(value)


def links_at(history: ItemHistory | None, rel: str, at: int) -> set[int]:
    """Targets of links of type ``rel`` (any case) held at ``at``."""
    held: set[int] = set()
    want = rel.casefold()
    for change in _changes(history, "link", at):
        if (change.rel or "").casefold() != want or change.target is None:
            continue
        if change.action == "added":
            held.add(change.target)
        else:
            held.discard(change.target)
    return held


def _created(history: ItemHistory | None) -> int:
    return (history.created_at or 0) if history is not None else 0


def _linked_at(history: ItemHistory | None, at: int) -> set[int]:
    """Targets of links of any type held at ``at``, as the execution view attaches Tasks."""
    kinds = {c.rel.casefold() for c in _changes(history, "link", at) if c.rel}
    return {target for rel in kinds for target in links_at(history, rel, at)}


def brq_at(data: Input, ado_id: int, at: int) -> int | None:
    """The BRQ above a spec item at ``at`` by its parent links, None when they don't lead to one."""
    seen: set[int] = set()
    todo = [ado_id]
    while todo:
        current = todo.pop()
        spec = data.spec_items.get(current)
        if spec is None or current in seen:
            continue
        if spec.type == BRQ_TYPE:
            return current
        seen.add(current)
        todo += sorted(links_at(spec.history, PARENT, at))
    return None


def _first_tagged_after(history: ItemHistory | None, tag: str, after: int, until: int):
    """When ``tag`` was first added after ``after`` and by ``until``, else None."""
    want = tag.casefold()
    for change in _changes(history, "tags", until):
        if change.at > after and want in (t.casefold() for t in change.added):
            return change.at
    return None


def _entered_after(history: ItemHistory | None, rel: srs.Config, after: int, until: int):
    """When the item first moved into the release iteration after ``after``, else None."""
    for change in _changes(history, "iteration", until):
        if change.at > after and rel.is_release(change.value):  # type: ignore[arg-type]
            return change.at
    return None


# --- the model --------------------------------------------------------------------------


@dataclass(frozen=True)
class SrsResult:
    id: int
    uid: str
    brq_id: int
    state: str  # in, not_in or unknown
    last_merge: int | None = None
    last_verified: int | None = None  # last close of a linked Bug opened before the cap
    margin: int | None = None  # cut-off minus the later of the two (or the last Task close)
    flags: tuple[str, ...] = ()
    # (Task ID, key of REASONS) that a person has to look at; Task 0 is the SRS itself.
    check: tuple[tuple[int, str], ...] = ()


@dataclass
class BrqResult:
    id: int
    uid: str
    set: str  # planned or late
    state: str
    srs: list[SrsResult] = field(default_factory=list)
    must_must: str = ""  # planning, after_planning or ""
    goals: tuple[int, ...] = ()
    rank: float | None = None  # at the planning date (late: when it entered)
    position: int | None = None  # competition rank among planned ranked BRQs
    spill_over: bool = False
    stage_at_cutoff: str = ""
    entered: int | None = None  # late additions: when they moved in
    flags: tuple[str, ...] = ()


@dataclass
class MinorLoad:
    items: tuple[int, ...]  # critical-fix work items with a change shipped in a minor
    changes: int
    tags: tuple[str, ...]


@dataclass
class Release:
    config: Config
    as_of: int
    brqs: list[BrqResult]
    author_hours: dict[str, float] | None  # None: no input to split by
    minor: MinorLoad | None  # None: critical_fix_tag or previous_line missing
    line_tagged: bool  # the line has a tag by the cap
    notes: list[str] = field(default_factory=list)
    unread: int = 0  # BRQs whose plan and tags the input doesn't show
    unread_must_must: tuple[int, ...] = ()  # those of them that ``must_must_ids`` lists

    @property
    def cap(self) -> int:
        return min(self.config.release, self.as_of)

    @property
    def planned(self) -> list[BrqResult]:
        return [b for b in self.brqs if b.set == PLANNED]

    @property
    def late(self) -> list[BrqResult]:
        return [b for b in self.brqs if b.set == LATE]


def _merges(data: Input) -> dict[int, int]:
    """Change number -> time of its last merge, for changes whose last ending is a merge."""
    found: dict[int, int] = {}
    for topic_id in sorted(data.topics):
        for change in data.topics[topic_id].changes:
            ends = [e for e in change.events if e.kind in ("merged", "abandoned")]
            if ends and ends[-1].kind == "merged":
                found.setdefault(change.number, ends[-1].at)
    return found


def _item_changes(data: Input, wi_id: int, merges: dict[int, int]) -> list[int]:
    """Merged changes of the work item's code topics."""
    out: set[int] = set()
    for topic in data.topics_of(wi_id):
        out.update(c.number for c in topic.changes if c.number in merges)
    return sorted(out)


@dataclass(frozen=True)
class Extra:
    """Containment table columns ``release_tail.Row`` leaves out."""

    branch: str
    tag: str


def read_extras(path: Path) -> dict[int, Extra]:
    """``branch`` and ``tag`` of a table that ``release_tail.read_table`` has validated."""
    reader = csv.DictReader(io.StringIO(path.read_text(encoding="utf-8")), delimiter="\t")
    return {int(r["change"]): Extra(r["branch"], r["tag"]) for r in reader}


def _origin(changes: dict[int, Change], number: int | None) -> tuple[str, str] | None:
    """What a change shares with its cherry-picks."""
    change = changes.get(number) if number is not None else None
    return (change.repo, change.change_id) if change and change.change_id else None


def _srs_verdict(
    task_changes: list[list[int]],
    changes_by_number: dict[int, Change],
    table: dict[int, release_tail.Row],
    extras: dict[int, Extra],
    config: Config,
    cap: int,
    line_first: int | None,
) -> tuple[str, list[int], set[str], list[int]]:
    """Whether an SRS with these Tasks' merged changes is in the release.

    ``line_first`` is the release line's first tag by the cap, None when it has none.
    Per change: on the release line it is in when its first tag is by the cap. A trunk
    change tagged on a major earlier in release order is in once the release line has a
    tag, since the line inherits it (``contain`` gives a trunk change the first major in
    release order whose tag holds it); on a later major it is not. A trunk change on a
    line the config doesn't list is unknown (``unknown:line_not_in_config``). Untagged or
    tagged later it is not; unknown or missing from the table it is unknown. A cherry-pick to
    another line and an untracked branch are left out. A trunk change that is not on the line is
    left out when a change of its Task on the line has its Change-Id and repo; when the Task has
    changes on the line but none with that Change-Id, it is unknown (``pick_not_paired``).
    Any change not in decides ``not_in``; else any unknown
    gives ``unknown``. Returns the state, the changes that counted, the
    flags and the changes left out as other lines' or untracked ones.
    """
    verdicts: list[str] = []
    counted: list[int] = []
    flags: set[str] = set()
    outside: list[int] = []
    for changes in task_changes:
        rows = [(n, table.get(n), _branch(extras, n)) for n in changes]
        on_branch = {
            _origin(changes_by_number, number)
            for number, row, branch in rows
            if row is not None and branch != config.trunk and row.line == config.line
        }
        for number, row, branch in rows:
            if row is None:
                verdicts.append(UNKNOWN)
                flags.add(f"unknown:{release_tail.NOT_IN_TABLE}")
                counted.append(number)
                continue
            if row.status == "untracked":
                flags.add("untracked_changes")
                outside.append(number)
                continue
            trunk = branch == config.trunk
            if not trunk and row.line != config.line:
                flags.add("other_line")
                outside.append(number)
                continue
            on_line = row.line == config.line
            origin = _origin(changes_by_number, number)
            picked = origin is not None and origin in on_branch
            tagged = row.status == "tagged" and row.tag_at is not None
            if on_line and tagged and row.tag_at <= cap:  # type: ignore[operator]
                verdicts.append(IN)
            elif trunk and not on_line and tagged and row.line not in config.lines:
                if picked:
                    flags.add("picked")
                    continue
                verdicts.append(UNKNOWN)
                flags.add("unknown:line_not_in_config")
            elif trunk and not on_line and tagged and _earlier(config, row.line):
                if line_first is None:
                    verdicts.append(NOT_IN)  # the release line has no tag yet
                else:
                    verdicts.append(IN)  # inherited from an earlier major
            elif trunk and not on_line and picked:
                flags.add("picked")
                continue
            elif trunk and not on_line and on_branch and row.status != UNKNOWN:
                verdicts.append(UNKNOWN)
                flags.add("unknown:pick_not_paired")
            elif row.status == UNKNOWN:
                verdicts.append(UNKNOWN)
                flags.add(f"unknown:{row.reason}")
            else:
                verdicts.append(NOT_IN)
                if row.status == "tagged" and on_line:
                    flags.add("shipped_later")
            counted.append(number)
    if NOT_IN in verdicts:
        return NOT_IN, counted, flags, outside
    if UNKNOWN in verdicts:
        return UNKNOWN, counted, flags, outside
    if IN in verdicts:
        return IN, counted, flags, outside
    if "untracked_changes" in flags:
        flags.add("unknown:untracked")
        return UNKNOWN, counted, flags, outside
    return NOT_IN, counted, flags, outside


def _closed_at(data: Input, wi_id: int, at: int) -> int | None:
    """The Task's final close at ``at``, or None when it is not Closed then."""
    item = data.work_items[wi_id]
    states = [s for s in item.states if s.at <= min(at, data.cutoff(wi_id))]
    if not states or states[-1].state != "Closed":
        return None
    return states[-1].at


def _brq_state(states: list[str]) -> str:
    if not states:
        return MISSED
    if IN in states and NOT_IN in states:
        return PARTIAL
    if UNKNOWN in states:
        return UNKNOWN
    return SHIPPED if all(s == IN for s in states) else MISSED


def _stage_order() -> dict[str, int]:
    names = (*srs.STAGES, *srs.TAIL_STAGES, DONE)
    return {name: i for i, name in enumerate(names)}


def _earlier(config: Config, name: str) -> bool:
    """Whether the major ``name`` comes before the release line in release order."""
    return name in config.lines and config.lines.index(name) < config.lines.index(config.line)


def _current(stages: srs.SrsStages, config: Config) -> str:
    """The first open or unknown stage on the release line or a later one (the next major
    included), else ``done``. An earlier line's tail (a backport, or a trunk change the line
    inherits) does not set it, unless it is unknown: unknown containment never reads done."""
    tails = [s for s in stages.tails if not _earlier(config, s.line) or s.status == "unknown"]
    for stage in (*stages.stages, *tails):
        if stage.status in ("open", "unknown"):
            return stage.stage
    return DONE


def _clip(data: Input, at: int) -> Input:
    """The input as it was known at ``at``."""
    return replace(
        data,
        as_of=min(at, data.as_of),
        cutoffs={wi: min(data.cutoff(wi), at) for wi in data.work_items},
    )


def compute_release(
    data: Input,
    view: ExecutionView,
    events: stage_events.Events,
    config: Config,
    table: dict[int, release_tail.Row],
    extras: dict[int, Extra],
    prefix: str = DECOMPOSITION_PREFIX,
) -> Release:
    as_of = data.as_of
    if as_of < config.planning:
        raise InputError("the input's as_of is before the planning date: the sets are unknown")
    notes: list[str] = []
    planning, cutoff = config.planning, config.cutoff
    until = min(config.release, as_of)  # moves and marks are read up to here
    cap = until  # a change ships when its first tag is by here
    rel = config.release_iteration
    if as_of < cutoff:
        notes.append("as_of is before the cut-off: stages and scope are as of as_of")
    elif as_of < config.release:
        notes.append("as_of is before the release date: moves and tags are read up to as_of")
    line_first = min(
        (
            r.tag_at
            for r in table.values()
            if r.line == config.line and r.status == "tagged" and r.tag_at is not None
            if r.tag_at <= cap
        ),
        default=None,
    )
    line_tagged = line_first is not None
    unlisted = sorted({r.line for r in table.values() if r.line and r.line not in config.lines})
    if unlisted:
        notes.append(
            "Lines in the containment table that `lines` doesn't list: " + ", ".join(unlisted)
        )
    if not line_tagged:
        notes.append(
            f"no change in the containment table is first tagged on line {config.line} by "
            f"{format_time(cap)}: taken as the line having no release tag, so nothing shipped"
        )
    if table and not any(_branch(extras, n) == config.trunk for n in table):
        notes.append(
            f"no change in the containment table is on the trunk branch {config.trunk}: "
            "check `trunk` in the config, or every trunk change is left out"
        )

    features = {s.ado_id: s for s in view.spec_items.values() if s.type == BRQ_TYPE}
    srs_of: dict[str, list[ViewSpecItem]] = defaultdict(list)
    for item in view.srs.values():
        if item.brq:
            srs_of[item.brq].append(item)
    tasks_of: dict[str, list[int]] = defaultdict(list)
    bugs_of: dict[str, list[release_tail.Bug]] = defaultdict(list)
    absent_of: dict[str, list[int]] = defaultdict(list)  # Tasks that the input lacks
    unlinked_of: dict[int, list[int]] = defaultdict(list)  # SRS ID -> Tasks it had, not now
    srs_items = {i: s for i, s in data.spec_items.items() if s.type == SRS_TYPE}
    srs_links = {i: _linked_at(s.history, cutoff) for i, s in srs_items.items()}
    known = {*data.work_items, *data.spec_items, *view.items}
    lost_children = {
        i: sorted(links_at(s.history, CHILD, cutoff) - known) for i, s in srs_items.items()
    }
    for wi_id, item in sorted(data.work_items.items()):
        if item.type not in release_tail.RELEASE_CODE_TYPES:
            continue
        link = view.items.get(wi_id)
        now = {
            view.spec_items[u].ado_id for u in (link.srs if link else ()) if u in view.spec_items
        }
        had = _linked_at(item.history, cutoff)
        had |= {i for i, targets in srs_links.items() if wi_id in targets}
        for target in sorted(had - now):
            unlinked_of[target].append(wi_id)
    absent = 0
    for wi_id, link in sorted(view.items.items()):
        if not link.srs:
            continue
        item = data.work_items.get(wi_id)
        types = {link.type, item.type if item else link.type}
        if types & set(release_tail.RELEASE_CODE_TYPES):
            if item is None or len(types) > 1:
                absent += 1
                for uid in link.srs:
                    absent_of[uid].append(wi_id)
                continue
            for uid in link.srs:
                tasks_of[uid].append(wi_id)
        elif link.type == "Bug":
            if item is None or item.type != "Bug":
                absent += 1
                continue
            bug = release_tail.Bug.of(item, data.cutoff(wi_id))
            for uid in link.srs:
                bugs_of[uid].append(bug)
    children_of: dict[str, list[int]] = {}
    for item in view.srs.values():
        children_of[item.uid] = lost_children.get(item.ado_id, [])
    if absent:
        notes.append(f"Tasks and Bugs linked to an SRS in the view but not in the input: {absent}")
    merges = _merges(data)
    evidence = _Evidence(
        data,
        config,
        table,
        extras,
        line_first,
        merges,
        tasks_of,
        absent_of,
        children_of,
        unlinked_of,
        bugs_of,
        prefix,
    )
    by_srs_id = {s.ado_id: s for s in view.srs.values()}
    # Where each SRS was when the scope was promised and when it was cut off.
    dates = {at: _brqs_at(data, at) for at in (planning, cutoff)}
    moved: list[int] = []
    unproven = sum(
        1
        for i in {*srs_items, *(s.ado_id for s in view.srs.values())} - set(dates[cutoff])
        if not (i in srs_items and _created(srs_items[i].history) > cutoff)
    )
    at_cutoff = srs.compute_stages(_clip(data, cutoff), view, events, config.stages, prefix, table)
    stage_of = {s.uid: _current(s, config) for s in at_cutoff.srs}
    order = _stage_order()

    brqs: list[BrqResult] = []
    no_history = 0
    goal_moves = 0
    for ado_id, spec in sorted(data.spec_items.items()):
        if spec.type != BRQ_TYPE:
            continue
        history = spec.history
        if history is None:
            no_history += 1
            continue
        if rel.is_release(iteration_at(history, planning)):
            kind, fixed_at, entered = PLANNED, planning, None
        else:
            entered = _entered_after(history, rel, planning, until)
            if entered is None:
                continue
            kind, fixed_at = LATE, entered
        flags: list[str] = []
        link = features.get(ado_id)
        uid = link.uid if link is not None else (spec.uid or "")
        result = BrqResult(ado_id, uid, kind, UNKNOWN, entered=entered)
        result.rank = rank_at(history, fixed_at)
        if ado_id in config.must_must_ids:
            result.must_must = AT_PLANNING if kind == PLANNED else AFTER_PLANNING
        if config.must_must_tag:
            tagged = config.must_must_tag.casefold() in tags_at(history, fixed_at)
            if kind == PLANNED and tagged:
                result.must_must = AT_PLANNING
            elif tagged or _first_tagged_after(history, config.must_must_tag, planning, until):
                result.must_must = AFTER_PLANNING
        if config.goal_link_type:
            result.goals = tuple(sorted(links_at(history, config.goal_link_type, fixed_at)))
            if kind == PLANNED and links_at(history, config.goal_link_type, until) != set(
                result.goals
            ):
                goal_moves += 1
        in_release_now = rel.is_release(iteration_at(history, until))
        result.spill_over = kind == PLANNED and not in_release_now
        if kind == LATE and not in_release_now:
            flags.append("moved_out")
        if link is None:
            flags.append("not_in_view")
            result.flags = tuple(flags)
            result.stage_at_cutoff = ""
            brqs.append(result)
            continue
        for item in sorted(srs_of.get(link.uid, []), key=lambda s: s.ado_id):
            spec_item = data.spec_items.get(item.ado_id)
            created = spec_item.history.created_at if spec_item and spec_item.history else None
            if created is not None and created > cutoff:
                continue  # not in scope at the cut-off
            result.srs.append(_srs_result(evidence, item, ado_id))
        held = {s.id for s in result.srs}
        owners = dates.values() if kind == PLANNED else [dates[cutoff]]
        before = {i for owner in owners for i, brq in owner.items() if brq == ado_id}
        for srs_id in sorted(before - held):
            moved.append(srs_id)
            there = by_srs_id.get(srs_id)
            if there is None:
                gone = SrsResult(
                    srs_id,
                    data.spec_items[srs_id].uid or "",
                    ado_id,
                    UNKNOWN,
                    flags=("srs_moved", "unknown:not_in_view"),
                    check=((0, "not_in_view"),),
                )
                result.srs.append(gone)
                continue
            found = _srs_result(evidence, there, ado_id)
            result.srs.append(replace(found, flags=tuple(sorted({*found.flags, "srs_moved"}))))
        if not result.srs:
            flags.append(NO_SRS)
            result.state = MISSED
            result.stage_at_cutoff = NO_SRS
        else:
            result.state = _brq_state([s.state for s in result.srs])
            stages = [stage_of[s.uid] for s in result.srs if s.uid in stage_of]
            result.stage_at_cutoff = min(stages, key=order.__getitem__) if stages else ""
        result.flags = tuple(flags)
        brqs.append(result)

    _rank(brqs, config.rank_order)
    if moved:
        notes.append(
            "SRS that left their BRQ after planning or the cut-off, still counted for it: "
            + _plain_ids(tuple(sorted(set(moved))))
        )
    if unproven:
        notes.append(
            f"SRS whose BRQ at the cut-off the input's links don't show: {unproven}. When one of "
            "them left its BRQ or the view, that is not noticed, and the BRQ can look shipped"
        )
    if no_history:
        notes.append(f"BRQs in the input without history, so in no set: {no_history}")
    missing = sum(1 for f in features if f not in data.spec_items)
    if missing:
        notes.append(f"BRQs in the view but not in the input, so in no set: {missing}")
    if goal_moves:
        notes.append(f"Planned BRQs whose goal links changed after planning: {goal_moves}")
    if events.skipped:
        notes.append(f"Stage events of kinds this version does not read: {events.skipped}")
    return Release(
        config=config,
        as_of=as_of,
        brqs=brqs,
        author_hours=_author_hours(data, view, brqs, config, prefix),
        minor=_minor_load(data, table, extras, merges, config, until),
        line_tagged=line_tagged,
        notes=notes,
        unread=no_history + missing,
        unread_must_must=tuple(
            i
            for i in config.must_must_ids
            if i not in data.spec_items or data.spec_items[i].history is None
        ),
    )


def _brqs_at(data: Input, at: int) -> dict[int, int]:
    """SRS -> the BRQ above it at ``at``, for those whose links show one."""
    found = {i: brq_at(data, i, at) for i, s in data.spec_items.items() if s.type == SRS_TYPE}
    return {i: brq for i, brq in found.items() if brq is not None}


@dataclass(frozen=True)
class _Evidence:
    """What decides whether an SRS is in the release."""

    data: Input
    config: Config
    table: dict[int, release_tail.Row]
    extras: dict[int, Extra]
    line_first: int | None
    merges: dict[int, int]
    tasks_of: dict[str, list[int]]
    absent_of: dict[str, list[int]]
    children_of: dict[str, list[int]]
    unlinked_of: dict[int, list[int]]
    bugs_of: dict[str, list[release_tail.Bug]]
    prefix: str

    @cached_property
    def changes(self) -> dict[int, Change]:
        return {c.number: c for t in self.data.topics.values() for c in t.changes}

    @cached_property
    def reverts(self) -> dict[object, list[int]]:
        """What a merged revert took back -> the revert: a change number, and its origin, which
        stands for the change's cherry-picks too."""
        found: dict[object, list[int]] = defaultdict(list)
        for number in sorted(self.merges):
            target = self.changes[number].reverts
            if target is not None:
                for key in {target, _origin(self.changes, target)} - {None}:
                    found[key].append(number)
        return found

    def _is_here(self, number: int, unsure: bool) -> bool:
        """Whether the release holds the change; ``unsure`` when the table can't tell."""
        row = self.table.get(number)
        if row is None or row.status == UNKNOWN:
            return unsure
        if row.status != "tagged" or row.tag_at is None:
            return False
        if row.line == self.config.line:
            return row.tag_at <= min(self.config.release, self.data.as_of)
        on_trunk = _branch(self.extras, number) == self.config.trunk
        return on_trunk and _earlier(self.config, row.line)

    def _undone(
        self, number: int, unsure: bool = True, seen: frozenset[int] = frozenset()
    ) -> list[int]:
        """The reverts of the change in this release that nothing in it takes back.

        A revert that the table can't place counts, but one that would take it back doesn't.
        """
        seen |= {number}
        keys = {number, _origin(self.changes, number)} - {None}
        by = {n for key in keys for n in self.reverts.get(key, ())} - seen
        return sorted(
            n for n in by if self._is_here(n, unsure) and not self._undone(n, not unsure, seen)
        )

    def is_reverted(self, merged: list[int], counted: list[int]) -> bool:
        """Whether a change of a Task is taken back, and its SRS has no later one in that repo."""
        own = {*counted, *(_origin(self.changes, n) for n in counted)} - {None}
        for number in set(merged) & set(counted):
            change = self.changes[number]
            if {change.reverts, _origin(self.changes, change.reverts)} & own:
                continue  # it took back the SRS's own work, which is asked about itself
            for by in self._undone(number):
                later = (
                    n
                    for n in counted
                    if n != by
                    and self.merges[n] > self.merges[by]
                    and self.changes[n].repo == change.repo
                    and self.changes[n].reverts is None
                )
                if not any(later):
                    return True
        return False

    def has_open_change(self, wi_id: int, here: set) -> bool:
        """A change that is neither merged nor abandoned, and isn't a pick of one that is here."""
        cap = min(self.config.release, self.data.as_of)
        for topic in self.data.topics_of(wi_id):
            for change in topic.changes:
                if change.number in self.merges or not change.events or change.events[0].at > cap:
                    continue
                ends = [e.kind for e in change.events if e.kind in ("abandoned", "restored")]
                if ends[-1:] != ["abandoned"] and _origin(self.changes, change.number) not in here:
                    return True
        return False

    def implements(self, wi_id: int) -> bool:
        activity = self.data.work_items[wi_id].activity(False, self.prefix)
        return activity != "decomposition"


def _srs_result(evidence: _Evidence, item: ViewSpecItem, brq_id: int) -> SrsResult:
    """Whether the SRS is in the release, and what a person has to look at when that is unknown.

    A Task is evidence only with merged code, or when ``no_code_ids`` lists it or its SRS. One
    without, one still open at the cap, one that the input lacks and one whose link to the SRS is
    gone can only turn ``in`` into ``unknown``. A Task created after the cut-off, or for the
    decomposition, has nothing to show.
    """
    data, config, merges = evidence.data, evidence.config, evidence.merges
    cap = min(config.release, data.as_of)
    tasks = evidence.tasks_of.get(item.uid, [])
    changes_of = {wi: _item_changes(data, wi, merges) for wi in tasks}
    work = [wi for wi in tasks if evidence.implements(wi)]
    check = [(wi, "task_not_in_input") for wi in evidence.absent_of.get(item.uid, [])]
    check += [(wi, "child_unknown") for wi in evidence.children_of.get(item.uid, [])]
    unlinked = evidence.unlinked_of.get(item.ado_id, [])
    check += [(wi, "task_unlinked") for wi in unlinked if evidence.implements(wi)]
    checked = set(config.no_code_ids)
    if item.ado_id in checked:
        checked |= {*tasks, *(wi for wi, _ in check)}
    flags: set[str] = set()
    last_merge = None
    code_end = None  # the last counted merge, or the last Task close of a no_code SRS
    if any(changes_of.values()):
        state, counted, flags, outside = _srs_verdict(
            list(changes_of.values()),
            evidence.changes,
            evidence.table,
            evidence.extras,
            config,
            cap,
            evidence.line_first,
        )
        last_merge = code_end = max((merges[n] for n in counted), default=None)
        for wi in work:
            if data.work_items[wi].states[0].at > config.cutoff:
                continue
            if _closed_at(data, wi, cap) is None:
                check.append((wi, "open_task"))
            elif not changes_of[wi]:
                check.append((wi, "no_code"))
        here = {_origin(evidence.changes, n) for n in counted} - {None}
        lost = {n for n in outside if _origin(evidence.changes, n) not in here}
        check += [(wi, "code_elsewhere") for wi in tasks if lost & set(changes_of[wi])]
        check += [(wi, "open_change") for wi in tasks if evidence.has_open_change(wi, here)]
        check += [(wi, "reverted") for wi in tasks if evidence.is_reverted(changes_of[wi], counted)]
        if "unknown:pick_not_paired" in flags:
            check.append((0, "pick_not_paired"))
    else:
        flags.add("no_code")
        closes = [_closed_at(data, wi, config.cutoff) for wi in work]
        if not work:
            flags.add("no_tasks")
            state = IN if item.ado_id in config.no_code_ids else NOT_IN
            if state == NOT_IN and any(wi not in checked for wi, _ in check):
                state = UNKNOWN
        elif all(c is not None for c in closes):
            state = IN
            code_end = max(c for c in closes if c is not None)
            check += [(wi, "no_code") for wi in work]
        else:
            state = NOT_IN
    check = sorted((wi, why) for wi, why in check if wi not in checked)
    if state == IN and evidence.line_first is None:
        state = NOT_IN  # nothing is in a release that has no tag yet
    if state == IN and check:
        state = UNKNOWN
    if state == UNKNOWN:
        flags |= {f"unknown:{why}" for _, why in check}
    verified = release_tail.verify(evidence.bugs_of.get(item.uid, []), cap, data.as_of)
    if verified.open:
        flags.add("open_at_release")
    last = None
    # No margin while a Bug is open, or for a no_code SRS whose Tasks are not all Closed.
    if not verified.open and not ("no_code" in flags and code_end is None):
        ends = [x for x in (code_end, verified.last_closed) if x is not None]
        last = max(ends, default=None)
    if data.spec_items.get(item.ado_id) is None:
        flags.add("srs_not_in_input")
    return SrsResult(
        id=item.ado_id,
        uid=item.uid,
        brq_id=brq_id,
        state=state,
        last_merge=last_merge,
        last_verified=verified.last_closed,
        margin=None if last is None else config.cutoff - last,
        flags=tuple(sorted(flags)),
        check=tuple(check) if state == UNKNOWN else (),
    )


def _rank(brqs: list[BrqResult], order: str) -> None:
    """Competition ranking of planned BRQs: 1 + the number ranked strictly above.

    Ties share a position, so a tie at a top-N boundary puts every tied BRQ in the top N.
    """
    ranked = [b for b in brqs if b.set == PLANNED and b.rank is not None]
    sign = 1 if order == "lowest_first" else -1
    for brq in ranked:
        assert brq.rank is not None
        brq.position = 1 + sum(
            1 for other in ranked if other.rank is not None and sign * other.rank < sign * brq.rank
        )


def _category(
    wi_id: int,
    view: ExecutionView,
    by_uid: dict[str, BrqResult],
    critical: set[int],
) -> str:
    link = view.items.get(wi_id)
    found: list[BrqResult] = []
    for srs_uid in link.srs if link is not None else ():
        spec = view.spec_items.get(srs_uid)
        if spec is not None and spec.brq in by_uid:
            found.append(by_uid[spec.brq])
    if any(b.must_must for b in found):
        return "must_must"
    if any(b.goals for b in found):
        return "goal_aligned"
    if wi_id in critical:
        return "critical_fix"
    return "other"


def _critical(data: Input, config: Config, at: int) -> set[int]:
    if not config.critical_fix_tag:
        return set()
    tag = config.critical_fix_tag.casefold()
    return {wi for wi, item in data.work_items.items() if tag in tags_at(item.history, at)}


def _author_hours(
    data: Input, view: ExecutionView, brqs: list[BrqResult], config: Config, prefix: str
) -> dict[str, float]:
    """Hours of ``coding`` and ``rework`` spans between planning and cut-off, per category.

    Elapsed time per work item, summed: not effort. A category without its input
    configured gets nothing; its time falls to the next category that applies.
    """
    by_uid = {b.uid: b for b in brqs if b.uid}
    critical = _critical(data, config, min(config.release, data.as_of))
    hours: dict[str, float] = dict.fromkeys(CATEGORIES, 0.0)
    for result in compute(data, prefix):
        category = None
        for span in result.spans:
            if span.kind not in AUTHOR_KINDS:
                continue
            start, end = max(span.start, config.planning), min(span.end, config.cutoff)
            if end <= start:
                continue
            if category is None:
                category = _category(result.item.id, view, by_uid, critical)
            hours[category] += (end - start) / (3600 * SECOND)
    return hours


def _minor_load(
    data: Input,
    table: dict[int, release_tail.Row],
    extras: dict[int, Extra],
    merges: dict[int, int],
    config: Config,
    until: int,
) -> MinorLoad | None:
    """Critical fixes whose change on the previous major's own branch was first tagged
    between the planning date and the release date (or as_of)."""
    if not config.critical_fix_tag or not config.previous_line:
        return None
    items: set[int] = set()
    changes: set[int] = set()
    tags: set[str] = set()
    critical = _critical(data, config, until)
    for wi_id in sorted(critical):
        for number in _item_changes(data, wi_id, merges):
            row = table.get(number)
            if (
                row is None
                or row.status != "tagged"
                or row.line != config.previous_line
                or _branch(extras, number) == config.trunk
                or row.tag_at is None
                or not config.planning <= row.tag_at <= until
            ):
                continue
            items.add(wi_id)
            changes.add(number)
            tags.add(extras[number].tag if number in extras else "")
    return MinorLoad(tuple(sorted(items)), len(changes), tuple(sorted(tags)))


def _branch(extras: dict[int, Extra], number: int) -> str:
    extra = extras.get(number)
    return extra.branch if extra is not None else ""


# --- outputs ----------------------------------------------------------------------------


def counts(brqs: list[BrqResult]) -> dict[str, int]:
    out = dict.fromkeys(BRQ_STATES, 0)
    for brq in brqs:
        out[brq.state] += 1
    return out


def _share_row(label: str, brqs: list[BrqResult]) -> list[str]:
    c = counts(brqs)
    total = len(brqs)
    share = f"{c[SHIPPED] / total:.0%}" if total else ""
    return [
        label,
        str(total),
        str(c[SHIPPED]),
        share,
        str(c[PARTIAL]),
        str(c[MISSED]),
        str(c[UNKNOWN]),
    ]


_SHARE_HEADER = ["Group", "BRQs", "Shipped", "Share", "Partial", "Missed", "Unknown"]


def _table(header: list[str], rows: list[list[str]]) -> str:
    lines = ["| " + " | ".join(header) + " |", "|" + " --- |" * len(header)]
    lines += ["| " + " | ".join(r) + " |" for r in rows]
    return "\n".join(lines) + "\n"


def top(brqs: list[BrqResult], n: int) -> list[BrqResult]:
    """Planned BRQs whose competition position is at most ``n``."""
    return [b for b in brqs if b.set == PLANNED and b.position is not None and b.position <= n]


def goal_groups(brqs: list[BrqResult]) -> dict[int | None, list[BrqResult]]:
    """Planned BRQs per goal; a BRQ with two goals is in both, one with none under None."""
    groups: dict[int | None, list[BrqResult]] = defaultdict(list)
    for brq in brqs:
        if brq.set != PLANNED:
            continue
        for goal in brq.goals or (None,):
            groups[goal].append(brq)
    return groups


def read_confirmed(path: Path) -> dict[int, str]:
    """BRQ -> what a person found: a tab-separated table with ``brq_id`` and ``state``."""
    try:
        reader = csv.DictReader(io.StringIO(path.read_text(encoding="utf-8-sig")), delimiter="\t")
    except (OSError, UnicodeDecodeError) as exc:
        raise InputError(f"{path}: not readable as a table") from exc
    if not {"brq_id", "state"} <= set(reader.fieldnames or ()):
        raise InputError(f"{path}: needs the tab-separated columns brq_id and state")
    found: dict[int, str] = {}
    for line, row in enumerate(reader, start=2):
        ado_id, state = (row["brq_id"] or "").strip(), (row["state"] or "").strip().casefold()
        if not (ado_id.isascii() and ado_id.isdigit()) or int(ado_id) in found:
            raise InputError(f"{path} line {line}: brq_id must be an ADO ID, each once")
        if state not in (SHIPPED, PARTIAL, MISSED):
            raise InputError(f"{path} line {line}: state must be shipped, partial or missed")
        found[int(ado_id)] = state
    if not found:
        raise InputError(f"{path}: has no rows")
    return found


def _confirmed(release: Release, confirmed: dict[int, str]) -> str:
    """How the computed states compare with what a person found."""
    states = {b.id: b.state for b in release.brqs}
    pairs = [(i, states.get(i, "in no set"), said) for i, said in sorted(confirmed.items())]
    wrong = [p for p in pairs if p[1] != p[2] and p[1] != UNKNOWN]
    false = [p for p in wrong if p[1] == SHIPPED]
    out = (
        f"BRQs checked: {len(pairs)}; same: {sum(a == b for _, a, b in pairs)}; "
        f"unknown here: {sum(a == UNKNOWN for _, a, _ in pairs)}; different: {len(wrong)}, "
        f"of them wrongly shipped here: {len(false)}.\n"
    )
    if false:
        out += "\n**Don't use the shares above before the wrongly shipped ones are explained.**\n"
    if wrong:
        rows = [
            [f"#{i}", here, said]
            for i, here, said in [*false, *(p for p in wrong if p not in false)]
        ]
        out += "\n" + _table(["BRQ", "Here", "By hand"], rows)
    return out


def _to_check(brqs: list[BrqResult]) -> list[list[str]]:
    """One row per thing that leaves an SRS unknown, must-must BRQs first."""
    rows = []
    for brq in sorted(brqs, key=lambda b: (b.must_must != AT_PLANNING, b.id)):
        for item in brq.srs:
            if item.state != UNKNOWN:
                continue
            why = [(f"#{wi}" if wi else "", REASONS[key]) for wi, key in item.check]
            known = {f"unknown:{key}" for key in REASONS}
            why += [("", f) for f in item.flags if f.startswith("unknown:") and f not in known]
            rows += [[f"#{brq.id}", f"#{item.id}", wi, text] for wi, text in why]
    return rows


def markdown(release: Release, confirmed: dict[int, str] | None = None) -> str:
    config = release.config
    planned = release.planned
    out = [f"# Release {config.line}\n\n"]
    out.append(
        _table(
            ["Setting", "Value"],
            [
                ["Release iteration", config.iteration.replace("|", "\\|")],
                ["Lines in release order", ", ".join(config.lines)],
                ["Previous line", config.previous_line or ""],
                ["Planning date", format_time(config.planning)],
                ["Cut-off", format_time(config.cutoff)],
                ["Release date", format_time(config.release)],
                ["Data as of", format_time(release.as_of)],
                [
                    "Rank order",
                    "lowest number first (1 is the top)"
                    if config.rank_order == "lowest_first"
                    else "highest number first",
                ],
            ],
        )
    )
    out.append("\n## Delivery\n\n")
    out.append(
        "Planned BRQs: in the release iteration at the planning date, the denominator of "
        "every share. A share counts shipped BRQs only.\n\n"
    )
    out.append(_table(_SHARE_HEADER, [_share_row("All planned", planned)]))

    out.append("\n## Must-must delivery\n\n")
    if not config.has_must_must:
        out.append("Unavailable: the config has no `must_must_tag` and no `must_must_ids`.\n")
    else:
        must = [b for b in planned if b.must_must == AT_PLANNING]
        # A promise that can't be looked up stays in the denominator.
        must += [
            BrqResult(i, "", PLANNED, UNKNOWN, must_must=AT_PLANNING)
            for i in release.unread_must_must
        ]
        out.append(_table(_SHARE_HEADER, [_share_row("Must-must at planning", must)]))
        missed = [b for b in must if b.state != SHIPPED]
        out.append("\nNot shipped: " + (_ids(missed) or "none") + "\n")
        later = [b for b in release.brqs if b.must_must == AFTER_PLANNING]
        if config.must_must_ids:
            found = {b.id for b in release.brqs}
            absent = tuple(sorted(set(config.must_must_ids) - found - {b.id for b in must}))
            out.append(
                "\nFrom the config's list, not from ADO. Listed but not planned, so not in the "
                "share; moved in after planning: "
                + (_ids(later) or "none")
                + "; in no set: "
                + _plain_ids(absent)
                + ".\n"
            )
        else:
            out.append("\nMarked after planning: " + (_ids(later) or "none") + "\n")
            if release.unread:
                out.append(
                    f"\n**{release.unread} BRQs have no history in the input. If one of them was "
                    "must-must, it is missing here and the share is too high.** "
                    "`must_must_ids` would count it as unknown.\n"
                )

    out.append("\n## To check by hand\n\n")
    rows = _to_check(planned)
    if rows:
        out.append(
            "Lost evidence never counts as shipped, so these SRS are unknown until a person has "
            "looked. When nothing is missing although no code is linked, list the Task or the "
            "SRS in `no_code_ids`; otherwise repair the link or the state in ADO.\n\n"
        )
        out.append(_table(["BRQ", "SRS", "Task", "Why"], rows))
    else:
        out.append("None.\n")

    if confirmed is not None:
        out.append("\n## Compared with a check by hand\n\n" + _confirmed(release, confirmed))

    out.append("\n## Goal coverage\n\n")
    if not config.goal_link_type:
        out.append("Unavailable: the config has no `goal_link_type`.\n")
    else:
        groups = goal_groups(release.brqs)
        rows = [_share_row(f"#{g}", groups[g]) for g in sorted(k for k in groups if k is not None)]
        rows.append(_share_row("No goal", groups.get(None, [])))
        rows.append(_share_row("Total", planned))
        out.append(_table(["Goal", *_SHARE_HEADER[1:]], rows))
        out.append("\nA BRQ with two goals counts once under each and once in the total.\n")

    out.append("\n## Rank share\n\n")
    rows = [_share_row(f"Top {n}", top(release.brqs, n)) for n in TOPS]
    rows.append(_share_row("Unranked", [b for b in planned if b.position is None]))
    out.append(_table(_SHARE_HEADER, rows))
    out.append(
        "\nRank at the planning date. Top N holds every BRQ ranked N or better, where a BRQ's "
        "rank is 1 plus the number ranked strictly above it: BRQs tied at the boundary are all "
        "in, so a group can hold more than N. Zero and no value are unranked. Ranks are only "
        "counted, never added.\n"
    )

    out.append("\n## Author-time share\n\n")
    hours = release.author_hours or {}
    total = sum(hours.values())
    available = {
        "must_must": config.has_must_must,
        "goal_aligned": bool(config.goal_link_type),
        "critical_fix": bool(config.critical_fix_tag),
        "other": True,
    }
    rows = []
    for category in CATEGORIES:
        if not available[category]:
            rows.append([category, "unavailable", ""])
            continue
        value = hours.get(category, 0.0)
        rows.append([category, f"{value:.1f}", f"{value / total:.0%}" if total else ""])
    out.append(_table(["Category", "Hours", "Share"], rows))
    out.append(
        "\n`coding` and `rework` span time between the planning date and the cut-off, elapsed "
        "per work item and summed, not effort. A span counts in the first category that "
        "applies, in this order; an unavailable category's time falls to the next.\n"
    )

    out.append("\n## Spill-over\n\n")
    spill = [b for b in planned if b.spill_over]
    if spill:
        rows = [[f"#{b.id}", b.state, b.stage_at_cutoff] for b in spill]
        out.append(_table(["BRQ", "State", "Stage at cut-off"], rows))
    else:
        out.append("None.\n")

    out.append("\n## Cut-off margin\n\n")
    scoped = [s for b in planned for s in b.srs]
    margins = [s.margin / (3600 * SECOND) for s in scoped if s.margin is not None]
    if margins:
        out.append(
            f"SRS of planned BRQs in scope at the cut-off: {len(scoped)}; with a margin: "
            f"{len(margins)}; median {percentile(margins, 0.5):.1f} h; smallest "
            f"{min(margins):.1f} h; after the cut-off: {sum(m < 0 for m in margins)}. "
            "Per SRS: `--srs`.\n"
        )
    else:
        out.append(
            f"SRS of planned BRQs in scope at the cut-off: {len(scoped)}; none has a margin.\n"
        )

    out.append("\n## Late additions\n\n")
    late = release.late
    if late:
        rows = [[f"#{b.id}", format_time(b.entered or 0), b.state, ";".join(b.flags)] for b in late]
        out.append(_table(["BRQ", "Entered", "State", "Flags"], rows))
    else:
        out.append("None.\n")

    out.append("\n## Minor-release load\n\n")
    if release.minor is None:
        missing = [k for k in ("critical_fix_tag", "previous_line") if not getattr(config, k)]
        out.append(
            "Unavailable: the config has no " + " and no ".join(f"`{k}`" for k in missing) + ".\n"
        )
    else:
        m = release.minor
        out.append(
            f"Critical fixes shipped in minors of {config.previous_line} between the planning "
            f"date and the release date: {len(m.items)} work items ({_plain_ids(m.items)}), "
            f"{m.changes} changes, {len(m.tags)} tags.\n"
        )
    if release.notes:
        out.append("\n## Notes\n\n")
        out += [f"- {note}\n" for note in release.notes]
    return "".join(out)


def _ids(brqs: list[BrqResult]) -> str:
    return ", ".join(f"#{b.id} ({b.state})" for b in brqs)


def _plain_ids(ids: tuple[int, ...]) -> str:
    return ", ".join(f"#{i}" for i in ids) or "none"


BRQ_COLUMNS = [
    "brq_id",
    "brq_uid",
    "set",
    "state",
    "srs_in_scope",
    "srs_in",
    "srs_not_in",
    "srs_unknown",
    "must_must",
    "goals",
    "rank",
    "position",
    "spill_over",
    "stage_at_cutoff",
    "entered_utc",
    "flags",
]
SRS_COLUMNS = [
    "srs_id",
    "srs_uid",
    "brq_id",
    "set",
    "state",
    "last_merge_utc",
    "last_verified_utc",
    "margin_s",
    "flags",
]


def _number(value: float | None) -> str:
    if value is None:
        return ""
    return str(int(value)) if float(value).is_integer() else str(value)


def _time(value: int | None) -> str:
    return "" if value is None else format_time(value)


def _seconds(us: int | None) -> str:
    if us is None:
        return ""
    return str(us // SECOND) if us % SECOND == 0 else str(us / SECOND)


def brqs_csv(release: Release) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(BRQ_COLUMNS)
    for b in release.brqs:
        states = [s.state for s in b.srs]
        writer.writerow(
            [
                b.id,
                b.uid,
                b.set,
                b.state,
                len(b.srs),
                states.count(IN),
                states.count(NOT_IN),
                states.count(UNKNOWN),
                b.must_must,
                ";".join(map(str, b.goals)),
                _number(b.rank),
                "" if b.position is None else b.position,
                "yes" if b.spill_over else "",
                b.stage_at_cutoff,
                _time(b.entered),
                ";".join(b.flags),
            ]
        )
    return out.getvalue()


def srs_csv(release: Release) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(SRS_COLUMNS)
    for b in release.brqs:
        for s in b.srs:
            writer.writerow(
                [
                    s.id,
                    s.uid,
                    s.brq_id,
                    b.set,
                    s.state,
                    _time(s.last_merge),
                    _time(s.last_verified),
                    _seconds(s.margin),
                    ";".join(s.flags),
                ]
            )
    return out.getvalue()
