"""SRS lead time from origin to release: stages L0 to L5 (CT-015), L6 and L7 (CT-023).

The design is docs/specs/value-stream.md#stages; what this module builds is described in
docs/specs/cycle-time.md#outputs. The unit is one SRS. Its milestones come from four
sources, none of them derived here:

- the execution view (BS): which Tasks are linked to the SRS, and the BRQ above it;
- ADO history in the input (CT-022): BRQ and SRS creation, origin date, iteration moves;
- the stage events file (BS-023): ``readiness_passed`` and ``readiness_lost``;
- cycle-time's own cycles (CT-012 activity, span engine bounds): Task creation, first
  Active and final Closed;
- for L6 and L7, the containment table of ``cycle-time contain`` (CT-016) and the Bugs the
  view links to the SRS; ``release_tail`` decides those milestones per release line.

Stages partition the time from the start to the last milestone that happened, or to
``as_of`` while a stage is open, so their durations always add up. No title, spec number
or person reaches any output; a team is the critical Task's team.
"""

from __future__ import annotations

import csv
import io
import json
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

from workflow_automations.cycle_time import events as stage_events
from workflow_automations.cycle_time import release_tail, specify
from workflow_automations.cycle_time.execution_view import ExecutionView, attach
from workflow_automations.cycle_time.model import (
    DECOMPOSITION_PREFIX,
    SECOND,
    Input,
    InputError,
    SpecItem,
    format_time,
)
from workflow_automations.cycle_time.report import percentile
from workflow_automations.cycle_time.spans import Result, compute

STAGES = ("L0", "L1", "L2", "L3", "L4", "L5")
TAIL_STAGES = ("L6", "L7")  # once per release line, after L5 (CT-023)
STAGE_NAMES = {
    "L0": "origin",
    "L1": "prioritize",
    "L2": "specify",
    "L3": "decompose",
    "L4": "wait_for_iteration",
    "L5": "cycle",
    "L6": "verify",
    "L7": "release_tail",
}
# unknown: L7 of a line whose containment is unknown; it has no end.
STATUSES = ("done", "open", "missing", "unavailable", "unknown")
NO_TEAM = "no team"
LEAD = "lead"  # summary row: start to the end of L5, for SRS whose L5 is done
MIN_CELL = 5
CONFIG_SCHEMA = "workflow-automations/cycle-time-srs-config"
CONFIG_VERSION = 1


class ConfigError(InputError):
    """The SRS config file is not readable."""


@dataclass(frozen=True)
class Config:
    # ADO iteration paths under which an iteration is a release iteration.
    release_roots: tuple[str, ...]

    def is_release(self, path: str | None) -> bool:
        if not path:
            return False
        norm = _path(path)
        return any(norm == root or norm.startswith(root + "\\") for root in self.release_roots)


def _path(value: str) -> str:
    """ADO paths ignore case and use backslashes; accept slashes too."""
    return value.replace("/", "\\").strip("\\").casefold()


def read_config(path: Path) -> Config:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ConfigError(f"{path}: no such config file") from exc
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise ConfigError(f"{path}: not JSON") from exc
    if not isinstance(raw, dict) or raw.get("schema") != CONFIG_SCHEMA:
        raise ConfigError(f"{path}: schema must be {CONFIG_SCHEMA!r}")
    if raw.get("version") != CONFIG_VERSION:
        raise ConfigError(f"{path}: version must be {CONFIG_VERSION}")
    roots = raw.get("release_iteration_roots")
    if (
        not isinstance(roots, list)
        or not roots
        or not all(isinstance(r, str) and _path(r) for r in roots)
    ):
        raise ConfigError(f"{path}: release_iteration_roots must be a non-empty list of paths")
    return Config(tuple(_path(r) for r in roots))


@dataclass(frozen=True)
class Stage:
    stage: str
    status: str
    start: int | None = None
    end: int | None = None
    flags: tuple[str, ...] = ()
    line: str = ""  # L6 and L7 only: the release line ("" for the next major)

    @property
    def duration(self) -> int | None:
        if self.start is None or self.end is None:
            return None
        return self.end - self.start


@dataclass
class SrsStages:
    srs_id: int
    uid: str
    brq_id: int | None
    team: str
    critical_task: int | None
    start: int
    stages: list[Stage]
    tasks: tuple[int, ...] = ()
    flags: tuple[str, ...] = ()
    # L2 split into drafting, review and gate time (CT-017); None when L2 has no times.
    specify: specify.SpecifySplit | None = None
    # L6 and L7 of every release line, in line order; empty until L5 is done or without a
    # containment table. Each line's pair continues L0 to L5 on its own.
    tails: list[Stage] = field(default_factory=list)

    @property
    def end(self) -> int:
        """End of the last stage that exists, on any line: a milestone, or as_of."""
        ends = [s.end for s in (*self.stages, *self.tails) if s.end is not None]
        return max(ends, default=self.start)

    def line_stages(self, line: str) -> list[Stage]:
        """L0 to L5 followed by one line's L6 and L7: stages that add up."""
        return [*self.stages, *(s for s in self.tails if s.line == line)]

    @property
    def lines(self) -> list[str]:
        return list(dict.fromkeys(s.line for s in self.tails))

    def stage(self, name: str) -> Stage | None:
        return next((s for s in self.stages if s.stage == name), None)


@dataclass
class Computed:
    srs: list[SrsStages]
    notes: list[str] = field(default_factory=list)
    # Per team label: (unlinked work items, all work items) in the input.
    unlinked: dict[str, tuple[int, int]] = field(default_factory=dict)


@dataclass(frozen=True)
class _Task:
    id: int
    team: str
    implementation: bool  # unclassified counts as implementation
    created: int
    first_active: int | None
    first_closed: int | None
    closed: int | None  # final close; None while open


def _team(team: str) -> str:
    return team or NO_TEAM


def _task(result: Result, as_of: int) -> _Task:
    item = result.item
    states = [s for s in item.states if s.at <= as_of]
    created = item.history.created_at if item.history and item.history.created_at else None
    if created is None:
        created = item.states[0].at
    active = next((s.at for s in states if s.state == "Active"), None)
    first_closed = next((s.at for s in states if s.state == "Closed"), None)
    closed = None
    if states and states[-1].state == "Closed":
        closed = states[-1].at
    return _Task(
        id=item.id,
        team=_team(item.team),
        implementation=result.activity != "decomposition",
        created=created,
        first_active=active,
        first_closed=first_closed,
        closed=closed,
    )


def _critical(tasks: list[_Task], as_of: int) -> _Task | None:
    """The Task that closes last; an open Task counts as closing at ``as_of``."""
    if not tasks:
        return None
    return max(tasks, key=lambda t: (t.closed if t.closed is not None else as_of, -t.id))


def _created(spec: SpecItem | None) -> int | None:
    if spec is None or spec.history is None:
        return None
    return spec.history.created_at


def _first_release_move(spec: SpecItem, config: Config, as_of: int) -> int | None:
    if spec.history is None:
        return None
    for change in spec.history.changes:
        if change.field == "iteration" and change.at <= as_of and config.is_release(change.value):
            return change.at
    return None


def _walk(
    start: int,
    milestones: list[int | None],
    unavailable: set[str],
    as_of: int,
    extra: dict[str, tuple[str, ...]],
) -> list[Stage]:
    """Cut [start, last milestone] (or [start, as_of]) into stages by the value-stream rules."""
    happened = [i for i, m in enumerate(milestones) if m is not None]
    last = happened[-1] if happened else -1
    # The open stage: the first one after the last milestone that happened and has data.
    current = next(
        (i for i in range(last + 1, len(STAGES)) if STAGES[i] not in unavailable), len(STAGES)
    )
    stages: list[Stage] = []
    cursor = start
    merged: list[str] = []
    for i, name in enumerate(STAGES):
        if i > current:
            break  # later stages don't exist yet
        if name in unavailable:
            stages.append(Stage(name, "unavailable", flags=extra.get(name, ())))
            continue
        if i == current:
            flags = ("open", *(f"merged:{m}" for m in merged), *extra.get(name, ()))
            stages.append(Stage(name, "open", cursor, max(as_of, cursor), flags))
            break
        at = milestones[i]
        if at is None:
            stages.append(Stage(name, "missing", flags=("missing", *extra.get(name, ()))))
            merged.append(name)
            continue
        flags = [f"merged:{m}" for m in merged]
        merged = []
        if at < cursor:
            at = cursor
            flags.insert(0, "out_of_order")
        stages.append(Stage(name, "done", cursor, at, (*flags, *extra.get(name, ()))))
        cursor = at
    return stages


def _tail_stages(cursor: int, tail: release_tail.LineTail, as_of: int) -> list[Stage]:
    """L6 and L7 of one line from the end of L5, by the value-stream rules."""
    line, verified = tail.line, tail.verified
    untracked = ("untracked_changes",) if tail.untracked else ()
    # On an unknown line, L6 counts every Bug opened by as_of: flagged, and left out of
    # the summary, because the real tag may be earlier.
    unknown = tuple(f"unknown:{r}" for r in tail.reasons)
    if tail.status == release_tail.TAGGED:
        cap = tail.tag_at
        assert cap is not None
        if cap < cursor:  # the tag came before the last Task closed
            flags = ("out_of_order", *(("open_at_release",) if verified.open else ()))
            return [
                Stage("L6", "done", cursor, cursor, flags, line),
                Stage("L7", "done", cursor, cursor, ("out_of_order", *untracked), line),
            ]
        if verified.open:
            l6 = Stage("L6", "done", cursor, cap, ("open_at_release",), line)
        else:
            end = max(verified.last_closed or cursor, cursor)
            l6 = Stage("L6", "done", cursor, end, (), line)
        assert l6.end is not None
        return [l6, Stage("L7", "done", l6.end, cap, untracked, line)]
    no_code = ("no_code",) if tail.status == release_tail.NO_CODE else ()
    if verified.open:
        # A Bug still open and no tag yet: verification is the current stage.
        flags = ("open", *no_code, *unknown, *untracked)
        return [Stage("L6", "open", cursor, max(as_of, cursor), flags, line)]
    end = max(verified.last_closed or cursor, cursor)
    l6 = Stage("L6", "done", cursor, end, (*no_code, *unknown), line)
    if tail.status == release_tail.NO_CODE:
        return [l6]
    if tail.status == release_tail.UNKNOWN:
        return [l6, Stage("L7", "unknown", end, None, (*unknown, *untracked), line)]
    return [l6, Stage("L7", "open", end, max(as_of, end), ("open", *untracked), line)]


def compute_stages(
    data: Input,
    view: ExecutionView,
    events: stage_events.Events,
    config: Config,
    prefix: str = DECOMPOSITION_PREFIX,
    table: dict[int, release_tail.Row] | None = None,
) -> Computed:
    """Stages of every SRS in the view; L6 and L7 only when a containment ``table`` is given."""
    as_of = data.as_of
    results = {r.item.id: r for r in compute(data, prefix)}
    notes: list[str] = []

    linked: dict[str, list[_Task]] = defaultdict(list)
    absent = 0
    for wi_id, link in view.items.items():
        if not link.srs or link.type != "Task":
            continue
        result = results.get(wi_id)
        if result is None or result.item.type != "Task":
            absent += 1
            continue
        task = _task(result, result.cutoff)
        for uid in link.srs:
            linked[uid].append(task)
    if absent:
        notes.append(f"Tasks linked to an SRS in the view but not in the input: {absent}")
    bugs: dict[str, list[release_tail.Bug]] = defaultdict(list)
    absent_bugs = 0
    if table is not None:
        for wi_id, link in view.items.items():
            if not link.srs or link.type != "Bug":
                continue
            item = data.work_items.get(wi_id)
            if item is None or item.type != "Bug":
                absent_bugs += 1  # missing, or of another type in the input
                continue
            bug = release_tail.Bug.of(item, data.cutoff(wi_id))
            for uid in link.srs:
                bugs[uid].append(bug)
    if absent_bugs:
        notes.append(
            f"Bugs linked to an SRS in the view but not in the input as Bugs: {absent_bugs}"
        )
    not_in_table: set[int] = set()
    merged = release_tail.merged(data) if table is not None else set()
    if table is not None:
        late = sum(r.tag_at is not None and r.tag_at > as_of for r in table.values())
        if late:
            notes.append(f"Containment table rows tagged after as_of, counted as untagged: {late}")

    out: list[SrsStages] = []
    skipped: list[int] = []
    for uid, srs in sorted(view.srs.items(), key=lambda kv: kv[1].ado_id):
        flags: list[str] = []
        brq_link = view.spec_items.get(srs.brq) if srs.brq else None
        if srs.brq and brq_link is None:
            flags.append("brq_not_in_view")
        brq = data.spec_items.get(brq_link.ado_id) if brq_link else None
        if brq_link is not None and _created(brq) is None:
            flags.append("brq_history_missing")
            brq = None
        unavailable: set[str] = set()
        milestones: list[int | None] = [None] * len(STAGES)
        if brq is not None:
            created = _created(brq)
            assert created is not None
            if brq.origin_at is not None:
                start = brq.origin_at
                milestones[0] = created
            else:
                start = created
                unavailable.add("L0")
            milestones[1] = _first_release_move(brq, config, as_of)
        else:
            created = _created(data.spec_items.get(srs.ado_id))
            if created is None:
                skipped.append(srs.ado_id)
                continue
            start = created
            unavailable.update(("L0", "L1"))
            if not srs.brq:
                flags.append("no_brq")
        if start > as_of:
            skipped.append(srs.ado_id)
            continue

        extra: dict[str, tuple[str, ...]] = {}
        readiness = [e for e in events.of(uid, stage_events.READINESS_KINDS) if e.at <= as_of]
        passed = next((e for e in readiness if e.kind == "readiness_passed"), None)
        if passed is not None:
            milestones[2] = passed.at
            if any(e.kind == "readiness_lost" and e.at > passed.at for e in readiness):
                extra["L2"] = ("readiness_lost",)

        tasks = sorted(linked.get(uid, []), key=lambda t: t.id)
        impl = [t for t in tasks if t.implementation]
        decomposition = [t for t in tasks if not t.implementation]
        decomposed = [t.first_closed for t in decomposition if t.first_closed is not None]
        if decomposed:
            milestones[3] = min(decomposed)
        elif impl:
            milestones[3] = min(t.created for t in impl)
        actives = [t.first_active for t in impl if t.first_active is not None]
        if actives:
            milestones[4] = min(actives)
        if impl and all(t.closed is not None for t in impl):
            milestones[5] = max(t.closed for t in impl if t.closed is not None)
        milestones = [m if m is None or m <= as_of else None for m in milestones]

        critical = _critical(impl, as_of) or _critical(decomposition, as_of)
        stages = _walk(start, milestones, unavailable, as_of, extra)
        tail_stages: list[Stage] = []
        l5 = stages[-1] if stages[-1].stage == "L5" else None
        if table is not None and l5 is not None and l5.status == "done" and l5.end is not None:
            changes = release_tail.srs_changes(data, [t.id for t in tasks], merged)
            not_in_table.update(changes - table.keys())
            for tail in release_tail.tails(changes, table, bugs.get(uid, []), as_of):
                tail_stages += _tail_stages(l5.end, tail, as_of)
        l2 = next((s for s in stages if s.stage == "L2"), None)
        split = None
        if l2 is not None and l2.start is not None and l2.end is not None:
            # A missing L1 merged into L2: its time is in the split too.
            split_flags = [f for f in l2.flags if f.startswith("merged:")]
            if l2.status == "open":
                split_flags.append("open")
            elif passed is not None and passed.at_source == "observed":
                split_flags.append(f"{specify.APPROXIMATE}_end")
            split = specify.split(
                data, srs.ado_id, uid, l2.start, l2.end, events, tuple(split_flags)
            )
        out.append(
            SrsStages(
                srs_id=srs.ado_id,
                uid=uid,
                brq_id=brq_link.ado_id if brq_link else None,
                team=critical.team if critical else NO_TEAM,
                critical_task=critical.id if critical else None,
                start=start,
                stages=stages,
                tasks=tuple(t.id for t in tasks),
                flags=tuple(flags),
                specify=split,
                tails=tail_stages,
            )
        )
    if skipped:
        notes.append(
            "SRS left out, no creation date in the input or starting after as_of: "
            + ", ".join(map(str, skipped))
        )
    if not_in_table:
        notes.append(
            "Merged changes missing from the containment table, so their L7 is unknown: "
            + str(len(not_in_table))
        )
    if events.skipped:
        notes.append(f"Stage events of kinds this version does not read: {events.skipped}")

    attached = attach(data, view)
    unlinked_ids = set(attached.unlinked)
    counts: dict[str, list[int]] = defaultdict(lambda: [0, 0])
    for item in data.work_items.values():
        counts[_team(item.team)][1] += 1
        counts[_team(item.team)][0] += item.id in unlinked_ids
    if view.unresolved:
        notes.append(f"Unresolved SRS links in the execution view: {view.unresolved}")
    return Computed(out, notes, {team: (u, n) for team, (u, n) in counts.items()})


# --- outputs ----------------------------------------------------------------------------

STAGE_COLUMNS = [
    "srs_id",
    "srs_uid",
    "brq_id",
    "team",
    "critical_task",
    "line",
    "stage",
    "name",
    "status",
    "start_utc",
    "end_utc",
    "duration_s",
    "flags",
]
SUMMARY_COLUMNS = [
    "team",
    "stage",
    "name",
    "count",
    "p50_h",
    "p95_h",
    "withheld",
    "unlinked",
    "work_items",
    "unlinked_share",
]


def _seconds(us: int) -> int | float:
    return us // SECOND if us % SECOND == 0 else us / SECOND


def stages_csv(computed: Computed) -> str:
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(STAGE_COLUMNS)
    for srs in computed.srs:
        for stage in (*srs.stages, *srs.tails):
            flags = list(stage.flags)
            if (
                stage.stage in ("L0", "L1")
                and srs.brq_id is not None
                and stage.status != "unavailable"
            ):
                flags.append("brq_shared")
            flags += srs.flags
            writer.writerow(
                [
                    srs.srs_id,
                    srs.uid,
                    "" if srs.brq_id is None else srs.brq_id,
                    srs.team,
                    "" if srs.critical_task is None else srs.critical_task,
                    stage.line,
                    stage.stage,
                    STAGE_NAMES[stage.stage],
                    stage.status,
                    "" if stage.start is None else format_time(stage.start),
                    "" if stage.end is None else format_time(stage.end),
                    "" if stage.duration is None else _seconds(stage.duration),
                    ";".join(flags),
                ]
            )
    return out.getvalue()


SPECIFY_COLUMNS = [
    "srs_id",
    "srs_uid",
    "team",
    "kind",
    "round",
    "start_utc",
    "end_utc",
    "duration_s",
    "flags",
]


def specify_csv(computed: Computed) -> str:
    """One row per specify span of every SRS whose L2 has times (CT-017).

    The spans of one SRS add up to its L2 row. Split flags (``open``,
    ``approximate_end``) are repeated on each of its rows.
    """
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(SPECIFY_COLUMNS)
    for srs in computed.srs:
        if srs.specify is None:
            continue
        for span in srs.specify.spans:
            writer.writerow(
                [
                    srs.srs_id,
                    srs.uid,
                    srs.team,
                    span.kind,
                    span.round,
                    format_time(span.start),
                    format_time(span.end),
                    _seconds(span.duration),
                    ";".join((*span.flags, *srs.specify.flags)),
                ]
            )
    return out.getvalue()


def summary(computed: Computed, min_cell: int = MIN_CELL) -> list[dict]:
    """p50 and p95 hours per team and stage over done stages, plus ``lead``.

    L6 and L7 give one value per SRS and release line; an unknown line's L6 is left out.

    L0 and L1 belong to the BRQ: they are counted once per BRQ, under the team of its last
    SRS (the one that ends latest), never once per SRS. A cell with fewer than
    ``min_cell`` values shows neither its count nor its percentiles.
    """
    values: dict[tuple[str, str], dict[object, int]] = defaultdict(dict)
    last_of_brq: dict[int, SrsStages] = {}
    for srs in computed.srs:
        if srs.brq_id is not None:
            seen = last_of_brq.get(srs.brq_id)
            if seen is None or (srs.end, -srs.srs_id) > (seen.end, -seen.srs_id):
                last_of_brq[srs.brq_id] = srs
    for srs in computed.srs:
        for stage in srs.stages:
            if stage.status != "done" or stage.duration is None:
                continue
            if stage.stage in ("L0", "L1"):
                if srs.brq_id is None or last_of_brq[srs.brq_id] is not srs:
                    continue  # counted once, with the BRQ's last SRS
                values[(srs.team, stage.stage)][("brq", srs.brq_id)] = stage.duration
            else:
                values[(srs.team, stage.stage)][srs.srs_id] = stage.duration
        for stage in srs.tails:  # one value per SRS and release line, known lines only
            unknown = any(f.startswith("unknown:") for f in stage.flags)
            if stage.status == "done" and stage.duration is not None and not unknown:
                values[(srs.team, stage.stage)][(srs.srs_id, stage.line)] = stage.duration
        l5 = srs.stage("L5")
        if l5 is not None and l5.status == "done" and l5.end is not None:
            values[(srs.team, LEAD)][srs.srs_id] = l5.end - srs.start
    order = {name: i for i, name in enumerate((*STAGES, *TAIL_STAGES, LEAD))}
    rows = []
    for (team, stage), per in sorted(
        values.items(), key=lambda kv: (kv[0][0] == NO_TEAM, kv[0][0], order[kv[0][1]])
    ):
        hours = [v / (3600 * SECOND) for v in per.values()]
        unlinked, total = computed.unlinked.get(team, (0, 0))
        withheld = len(hours) < min_cell
        rows.append(
            {
                "team": team,
                "stage": stage,
                "name": STAGE_NAMES.get(stage, "origin to last Task closed"),
                "count": "" if withheld else len(hours),
                "p50_h": "" if withheld else round(percentile(hours, 0.5), 2),
                "p95_h": "" if withheld else round(percentile(hours, 0.95), 2),
                "withheld": "yes" if withheld else "",
                "unlinked": unlinked,
                "work_items": total,
                "unlinked_share": f"{unlinked / total:.0%}" if total else "",
            }
        )
    return rows


def summary_csv(rows: list[dict]) -> str:
    out = io.StringIO()
    writer = csv.DictWriter(out, SUMMARY_COLUMNS, lineterminator="\n")
    writer.writeheader()
    writer.writerows(rows)
    return out.getvalue()
