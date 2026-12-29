"""Split each work item's cycle into spans that account for every second.

ADO bounds the cycle: it starts at the first Active entry and ends at the final
Closed entry (or at ``as_of`` while the item is open). Inside the cycle, the
critical topic's Gerrit and CI events decide what the work item is waiting on at
each moment, and ADO states are only cross-checked. The rules are in
docs/specs/cycle-time.md#span-rules.
"""

from __future__ import annotations

import bisect
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field, replace

from workflow_automations.cycle_time.model import (
    DECOMPOSITION_PREFIX,
    REVIEW_LABEL,
    SECOND,
    Build,
    ChangeEvent,
    Input,
    LabelRules,
    Nightly,
    Topic,
    WorkItem,
)

# Change events that bring an abandoned change back.
REVIVALS = ("restored", "merged")
AUTHOR_KINDS = ("coding", "rework")
GATE_KINDS = (
    "review_wait",
    "ci_queue",
    "ci_run",
    "ci_retry",
    "ci_failed",
    "submit_wait",
    "unattributed",
    "gate",
)
# Gate kinds that wait for CI: with label rules, their spans list the missing labels.
CI_WAIT_KINDS = ("ci_queue", "ci_run", "ci_retry", "ci_failed", "unattributed")
# After the merge; the last two replace close_lag for a Bug that a nightly verifies.
MERGED_KINDS = ("close_lag", "nightly_wait", "verify_wait")
SPAN_KINDS = AUTHOR_KINDS + GATE_KINDS + MERGED_KINDS + ("closed_interim", "parked")
# An author span after one of these starts a new round.
ROUND_BREAKERS = GATE_KINDS + ("close_lag", "closed_interim")


@dataclass(frozen=True)
class Span:
    kind: str
    round: int
    start: int
    end: int
    flags: tuple[str, ...] = ()
    # Required CI labels, as (change, label), that were not positive at some moment of a
    # CI wait span; empty without label rules.
    missing: tuple[tuple[int, str], ...] = ()

    @property
    def duration(self) -> int:
        return self.end - self.start


@dataclass(frozen=True)
class LabelSpan:
    """What one CI label of a topic was waiting on, over the changes that need it.

    ``kind`` is a CI span kind, ``rework``, ``ci_wait`` (no build that can set the label
    is queued) or ``passed``. ``missing`` holds the changes without a positive vote.
    """

    label: str
    kind: str
    start: int
    end: int
    missing: tuple[int, ...] = ()


@dataclass
class Result:
    item: WorkItem
    cycle_start: int | None = None
    cycle_end: int | None = None
    queue: tuple[int, int] | None = None
    spans: list[Span] = field(default_factory=list)
    flags: set[str] = field(default_factory=set)
    metrics: dict[str, int] = field(default_factory=dict)
    critical_topic: str | None = None
    topics: list[Topic] = field(default_factory=list)
    cutoff: int = 0  # observation cutoff of the item's input file
    activity: str | None = None  # one of model.ACTIVITIES for a Task, else None
    label_rules: LabelRules | None = None  # CI label rules of the item's input file

    @property
    def cycle_time(self) -> int | None:
        if self.cycle_start is None or self.cycle_end is None:
            return None
        return self.cycle_end - self.cycle_start


# ---------------------------------------------------------------------------
# ADO state timeline
# ---------------------------------------------------------------------------


def _ado_state_at(item: WorkItem, t: int) -> str:
    state = item.states[0].state
    for entry in item.states:
        if entry.at <= t:
            state = entry.state
        else:
            break
    return state


def _bounds(item: WorkItem, as_of: int, result: Result) -> bool:
    states = item.states
    first_active = next((s for s in states if s.state == "Active"), None)
    if first_active is None:
        result.flags.add("not_started")
        return False
    result.cycle_start = first_active.at
    if states[0].at < first_active.at:
        result.queue = (states[0].at, first_active.at)
    closes = [s for s in states if s.state == "Closed" and s.rev > first_active.rev]
    if states[-1].state == "Closed":
        result.cycle_end = states[-1].at
        if len(closes) > 1:
            result.flags.add("reopened")
    else:
        result.cycle_end = max(as_of, result.cycle_start)
        result.flags.add("open")
        if closes:
            result.flags.add("reopened")
    return True


# ---------------------------------------------------------------------------
# Topic state machine
# ---------------------------------------------------------------------------


@dataclass
class _ChangeState:
    exists: bool = False
    wip: bool = False
    # Code-Review votes by pseudonymous reviewer key; None is the change-level label.
    votes: dict[str | None, int] = field(default_factory=dict)
    # Reviewers whose −2 the author has already answered (a new patchset or Ready).
    # Gerrit keeps a −2 across patchsets, so it still blocks approval, but the ball is
    # back with the reviewer: it is review time, not author time.
    answered: set[str | None] = field(default_factory=set)
    merged: bool = False
    merged_at: int | None = None
    abandoned: bool = False
    patchset: int | None = None
    # CI label votes on the current patchset: label -> (value, identity of the vote).
    ci: dict[str, tuple[int, int]] = field(default_factory=dict)

    @property
    def approved(self) -> bool:
        return 2 in self.votes.values() and -2 not in self.votes.values()

    @property
    def rejected(self) -> bool:  # an outstanding negative vote
        return any(v < 0 and k not in self.answered for k, v in self.votes.items())

    def answer(self, keep_positive: bool) -> None:
        """The author answered: −2s stay (they block until withdrawn), the rest go."""
        blocks = {k for k, v in self.votes.items() if v == -2}
        self.votes = {k: v for k, v in self.votes.items() if v > 0 and keep_positive} | {
            k: -2 for k in blocks
        }
        self.answered = blocks


@dataclass
class _TopicState:
    changes: dict[int, _ChangeState] = field(default_factory=dict)
    # Finished pass/fail builds, oldest first. The verdict is re-derived from them at
    # each step rather than cached, so any later change of revision or composition
    # (an upload, a new change, an abandon, a merge of another patchset) retires it.
    finished: list[Build] = field(default_factory=list)
    # Last time the topic's composition changed: an upload, a change first seen through
    # any event, an abandon or a restore.
    composition_at: int | None = None
    _pending: dict[int, _ChangeState] | None = None
    # Label mode: required CI labels per change, and how each negative CI vote was
    # resolved, keyed by the vote event's identity (two votes can share a timestamp):
    # "rework", "retry" or "unresolved".
    required: dict[int, frozenset[str]] | None = None
    resolution: dict[int, str] = field(default_factory=dict)
    # When every live change last became merged; None while something is pending.
    completed_at: int | None = None

    def touched(self) -> None:
        self._pending = None
        self.finished = [b for b in self.finished if not self.retired(b)]

    def missing(self) -> list[tuple[int, str]]:
        """Required labels without a positive vote, as (change, label); failures included."""
        if self.required is None:
            return []
        return [
            (n, label)
            for n, c in sorted(self.pending().items())
            for label in sorted(self.required.get(n, ()))
            if c.ci.get(label, (0, 0))[0] <= 0
        ]

    def _failures(self, missing: Iterable[tuple[int, str]]) -> list[int]:
        """The negative votes among ``missing``, as vote-event identities."""
        votes = [self.changes[n].ci.get(label, (0, 0)) for n, label in missing]
        return [vote for value, vote in votes if value < 0]

    def _label_verdict(self) -> str | None:
        missing = self.missing()
        if self._failures(missing):
            return "fail"
        return None if missing else "pass"

    def explains(self, build: Build) -> bool:
        """Whether CI time may be booked to the build: it can set a label still missing.

        Where no pending change needs a label, there is nothing to match and every build
        counts, as it does without label rules.
        """
        if not self.required or not any(self.required.get(n) for n in self.pending()):
            return True
        return build.may_set(frozenset(label for _, label in self.missing()))

    def failure(self, label: str | None = None) -> str | None:
        """How the current CI failure was resolved: by new code, a re-run, or not yet.

        A −1 cannot tell a broken change from a network failure, so the next step
        decides: a new patchset means the author had work to do, a re-run on the same
        patchset means nobody changed the code. Build verdicts always count as rework.
        ``label`` asks about that label alone; None is returned when nothing failed.
        """
        if self.required is None:
            return "rework"
        failures = self._failures(m for m in self.missing() if label in (None, m[1]))
        found = {self.resolution.get(f, "unresolved") for f in failures}
        return next((o for o in ("rework", "unresolved", "retry") if o in found), None)

    def record(self, build: Build) -> None:
        """Keep a finished build, dropping the ones it makes redundant.

        ``tests_current`` depends only on the tested map and the queue time, and a later
        queue time only widens it. So an earlier build with the same map (or both
        without one) and an earlier or equal queue time is current only when this one
        is too, and this one comes first in ``verdict``. Repeated builds of the same
        revision set therefore keep one entry, while a verdict for another map stays
        available in case an abandon makes it current again.
        """
        self.finished = [
            b
            for b in self.finished
            if not (b.tested == build.tested and b.queued_at <= build.queued_at)
        ]
        self.finished.append(build)

    def live(self) -> list[_ChangeState]:
        return [c for c in self.changes.values() if c.exists and not c.abandoned]

    def pending(self) -> dict[int, _ChangeState]:
        if self._pending is None:
            self._pending = {
                n: c
                for n, c in self.changes.items()
                if c.exists and not c.abandoned and not c.merged
            }
        return self._pending

    def retired(self, build: Build) -> bool:
        """Stale for good: a tested change moved on (not abandoned: a restore at the same
        patchset makes the build count again), a sibling merged
        after the queue time without being tested, or (without ``tested``) the
        composition changed after the queue time."""
        if build.tested is None:
            return self.composition_at is not None and build.queued_at <= self.composition_at
        for number, patchset in build.tested.items():
            change = self.changes.get(number)
            if change is not None and change.exists:
                if change.patchset != patchset:
                    return True
        return any(
            c.merged and n not in build.tested and c.merged_at >= build.queued_at
            for n, c in self.changes.items()
            if c.exists and not c.abandoned
        )

    def tests_current(self, build: Build) -> bool:
        """Whether the build tested the topic's current revision and composition.

        With ``tested`` (change → patchset): every tested change must still be live at
        the tested patchset, every pending change must be tested, and a change merged
        at or after the build's queue time must have been tested too. Only a change merged
        strictly before the queue time was certainly in the base and may be left out.
        Without ``tested``, the build must have been queued strictly after the last
        upload, new change, abandon or restore; a tie at the same instant is ambiguous and the
        build counts as stale.
        """
        pending = self.pending()
        if not pending:
            return False
        if build.tested is None:
            return self.composition_at is None or build.queued_at > self.composition_at
        for number, patchset in build.tested.items():
            change = self.changes.get(number)
            if change is None or not change.exists or change.abandoned:
                return False
            if change.patchset != patchset:
                return False
        for number, change in self.changes.items():
            if not change.exists or change.abandoned or number in build.tested:
                continue
            if not change.merged or change.merged_at >= build.queued_at:
                return False  # a merge at the queue instant may not be in the base
        return True

    def verdict(self) -> str | None:
        if self.required is not None:
            return self._label_verdict()
        for build in reversed(self.finished):
            if self.tests_current(build):
                return build.result
        return None


@dataclass(frozen=True)
class _BuildEvent:
    at: int
    build: Build


def _apply(state: _TopicState, event: ChangeEvent | _BuildEvent, inferred: set[int]) -> None:
    if isinstance(event, _BuildEvent):
        if state.required is not None:
            return  # labels carry the verdict; builds only explain queue and run time
        if event.build.result in ("pass", "fail") and not state.retired(event.build):
            state.record(event.build)
        return  # infra and canceled ask nothing of the author
    change = state.changes.setdefault(event.change, _ChangeState())
    if not change.exists:
        # Any event proves the change exists, as in _critical_topic: a vote, a WIP
        # flag or a merge can be the first one observed. A new member changes the
        # topic's composition.
        change.exists = True
        state.composition_at = event.at
    if event.kind in REVIVALS:
        if change.abandoned:  # Gerrit merges no abandoned change, so a merge implies a restore
            change.abandoned = False
            state.composition_at = event.at
            state.completed_at = None  # the abandon no longer completes the topic
    if event.kind == "patchset":
        change.wip = event.wip
        change.patchset = event.patchset
        change.ci = {}  # CI labels are reset on every new patchset
        change.answer(keep_positive=event.keeps_votes)  # a Code-Review −2 is kept
        state.composition_at = event.at
        if not event.wip:
            inferred.add(event.at)  # coding ended by a non-WIP upload, not Ready-for-review
    elif event.kind == "ready":
        change.wip = False
        # The author has answered: objections are back with the reviewers.
        change.answer(keep_positive=True)
        inferred.discard(event.at)
    elif event.kind == "wip":
        change.wip = True
    elif event.kind == "vote" and event.label != REVIEW_LABEL:
        # A CI label counts only for the patchset it was cast on.
        if event.patchset is None or event.patchset == change.patchset:
            change.ci[event.label] = (event.value, id(event))
    elif event.kind == "vote" and event.patchset not in (None, change.patchset):
        pass  # a vote (or withdrawal) for another patchset doesn't touch the current one
    elif event.kind == "vote":
        if event.reviewer is None:
            change.votes = {None: event.value}  # change-level effective label
            change.answered = set()
        else:
            change.votes.pop(None, None)
            change.votes[event.reviewer] = event.value
            change.answered.discard(event.reviewer)
            change.answered.discard(None)
    elif event.kind == "merged":
        change.merged = True
        change.merged_at = event.at
    elif event.kind == "abandoned":
        change.abandoned = True
        state.composition_at = event.at
    state.touched()
    if state.pending() or not state.live():
        state.completed_at = None
    elif state.completed_at is None:
        state.completed_at = event.at


def _build_phase(current: list[Build], t: int) -> str | None:
    for build in current:
        if build.started_at is not None and build.started_at <= t:
            return "ci_run"
    if current:
        return "ci_queue"
    return None


def _label(
    state: _TopicState, active: list[Build], t: int, had_gate: bool, reopened: int | None
) -> str:
    author = "rework" if had_gate else "coding"
    live = state.live()
    pending = list(state.pending().values())
    if live and not pending:
        # Everything is merged. Only a reopen (Active again after a Closed) that came
        # after the topic was completed is new author work; a merge after the reopen
        # answers it, and the item waits for its bookkeeping close.
        done = state.completed_at
        return (
            author if reopened is not None and done is not None and reopened > done else "close_lag"
        )
    if not pending:
        return author
    verdict = state.verdict()
    failure = state.failure() if verdict == "fail" else None
    if failure == "rework":
        return author
    if any(c.wip or c.rejected for c in pending):
        return author
    phase = _build_phase([b for b in active if state.tests_current(b) and state.explains(b)], t)
    if phase:
        return phase
    if failure == "retry":
        return "ci_retry"  # a re-run follows without new code: likely infrastructure
    if failure == "unresolved":
        return "ci_failed"  # nothing has answered the failure yet
    if not all(c.approved for c in pending):
        return "review_wait"
    if verdict == "pass":
        return "submit_wait"
    return "unattributed"  # approved, but no build of this revision queued or passed yet


def completed_at(topic: Topic, end: int) -> int | None:
    """When the topic became complete, or None if it isn't by ``end``.

    A topic is complete when every live change (seen and not abandoned) is merged.
    It becomes complete at the event that makes it so: the last merge, or an
    abandon that removes the last pending change. Only events up to ``end`` count.
    """
    events = sorted(
        ((e.at, e.kind, c.number) for c in topic.changes for e in c.events if e.at <= end),
        key=lambda x: x[0],
    )
    seen: set[int] = set()
    gone: set[int] = set()
    merged: set[int] = set()
    done: int | None = None
    for at, kind, number in events:
        if kind == "abandoned":
            gone.add(number)
        else:
            seen.add(number)
            if kind in REVIVALS and number in gone:
                gone.discard(number)
                done = None  # the abandon no longer completes the topic
            if kind == "merged":
                merged.add(number)
        live = seen - gone
        complete = bool(live) and live <= merged
        if complete and done is None:
            done = at
        elif not complete:
            done = None
    return done


def _critical_topic(topics: list[Topic], end: int) -> Topic:
    """The topic that became complete last, else the one with the latest activity up to ``end``."""

    def key(topic: Topic) -> tuple[bool, int]:
        done = completed_at(topic, end)
        if done is not None:
            return (True, done)
        times = [e.at for c in topic.changes for e in c.events]
        for b in topic.builds:
            times += [t for t in (b.queued_at, b.started_at, b.finished_at) if t is not None]
        return (False, max((t for t in times if t <= end), default=0))

    return max(topics, key=key)


# ---------------------------------------------------------------------------
# Spans
# ---------------------------------------------------------------------------


def _union(a: tuple, b: tuple) -> tuple:
    return a if a == b else tuple(sorted({*a, *b}))


def _merge_intervals(pieces: Iterable[Span]) -> list[Span]:
    spans: list[Span] = []
    for piece in pieces:
        if piece.end <= piece.start:
            continue
        last = spans[-1] if spans else None
        if last and (last.kind, last.round, last.end) == (piece.kind, piece.round, piece.start):
            spans[-1] = replace(
                last,
                end=piece.end,
                flags=_union(last.flags, piece.flags),
                missing=_union(last.missing, piece.missing),
            )
        else:
            spans.append(piece)
    return spans


def _reopened_at(item: WorkItem, t: int) -> int | None:
    """When the item was last reopened, if ADO is Active at ``t`` after a Closed entry."""
    seen_closed = waiting = False
    state = None
    reopened = None
    for entry in item.states:
        if entry.at > t:
            break
        if entry.state == "Closed":
            seen_closed = waiting = True
        elif entry.state == "Active" and waiting:
            reopened, waiting = entry.at, False  # first Active after the latest Closed
        state = entry.state
    return reopened if state == "Active" and seen_closed else None


def _ado_override(item: WorkItem, t: int) -> str | None:
    state = _ado_state_at(item, t)
    if state == "Closed":
        return "closed_interim"
    if state == "Proposed":
        return "parked"
    return None


def _ado_only(item: WorkItem, result: Result) -> list[Span]:
    start, end = result.cycle_start, result.cycle_end
    cuts = sorted({start, end} | {s.at for s in item.states if start < s.at < end})
    labels = []
    rnd, had_gate = 1, False
    for a, b in zip(cuts, cuts[1:], strict=False):
        state = _ado_state_at(item, a)
        kind = _ado_override(item, a)
        if kind is None:
            if state == "Resolved":
                kind, had_gate = "gate", True
            else:
                if labels and labels[-1].kind in ("gate", "closed_interim"):
                    rnd += 1
                    had_gate = True
                kind = "rework" if had_gate else "coding"
        labels.append(Span(kind, rnd, a, b))
    return _merge_intervals(labels)


def _resolutions(topic: Topic, end: int) -> dict[int, str]:
    """Classify each negative CI vote by what answered it first, up to ``end``.

    A new patchset of that change means ``rework``. A build of the topic queued later
    that can set the label (any build whose labels are unknown), or a new vote on the
    same label and patchset, without new code means ``retry``. A tie goes to ``rework``,
    because an upload triggers its own build. Nothing by ``end`` (the work item's cycle
    end) means ``unresolved``, so later activity on a shared topic can't rewrite a closed
    item. One reverse pass per change keeps the next upload and the next vote per label
    and patchset; queues are bisected.
    """
    queues: dict[str, list[int]] = {}
    out: dict[int, str] = {}
    for change in topic.changes:
        events = [e for e in change.events if e.at <= end]
        on: list[int | None] = []  # patchset each event applies to
        patchset = None
        for event in events:
            if event.kind == "patchset":
                patchset = event.patchset
            on.append(event.patchset if event.patchset is not None else patchset)
        next_upload: int | None = None
        next_vote: dict[tuple[str, int | None], int] = {}
        for event, ps in zip(reversed(events), reversed(on), strict=True):
            if event.kind == "vote" and event.label != REVIEW_LABEL and event.value < 0:
                if event.label not in queues:
                    setters = [b for b in topic.builds if b.may_set(frozenset({event.label}))]
                    queues[event.label] = sorted(b.queued_at for b in setters if b.queued_at <= end)
                queued = queues[event.label]
                k = bisect.bisect_right(queued, event.at)
                reruns = [t for t in (next_vote.get((event.label, ps)),) if t is not None]
                if k < len(queued):
                    reruns.append(queued[k])
                first_rerun = min(reruns, default=None)
                if next_upload is not None and (first_rerun is None or next_upload <= first_rerun):
                    outcome = "rework"
                elif first_rerun is not None:
                    outcome = "retry"
                else:
                    outcome = "unresolved"
                out[id(event)] = outcome
            if event.kind == "patchset":
                next_upload = event.at
            elif event.kind == "vote" and event.label != REVIEW_LABEL:
                next_vote[(event.label, ps)] = event.at
    return out


def _sweep(
    topic: Topic,
    start: int,
    end: int,
    rules: LabelRules | None,
    inferred: set[int],
    also: Iterable[int] = (),
) -> Iterator[tuple[int, int, _TopicState, list[Build]]]:
    """Cut [start, end] at every event, build time and moment in ``also``.

    Yields each piece with the topic's state after all events up to its start and the
    builds then queued or running. The state is one object, updated between pieces.
    """
    events: list[ChangeEvent | _BuildEvent] = [e for c in topic.changes for e in c.events]
    events += [_BuildEvent(b.finished_at, b) for b in topic.builds if b.finished_at is not None]
    events.sort(key=lambda e: e.at)
    cuts = {start, end} | {t for t in also if start < t < end}
    cuts |= {e.at for e in events if start < e.at < end}
    for b in topic.builds:
        cuts |= {
            t
            for t in (b.queued_at, b.started_at, b.finished_at)
            if t is not None and start < t < end
        }
    cuts_sorted = sorted(cuts)

    # Builds sweep: `active` holds builds queued and not yet finished at the current cut.
    by_queue = sorted(topic.builds, key=lambda b: b.queued_at)
    active: list[Build] = []
    q = 0

    state = _TopicState()
    if rules is not None:
        state.required = {c.number: rules.required(c.repo, c.branch) for c in topic.changes}
        state.resolution = _resolutions(topic, end)
    i = 0
    for a, b in zip(cuts_sorted, cuts_sorted[1:], strict=False):
        while i < len(events) and events[i].at <= a:
            _apply(state, events[i], inferred)
            i += 1
        while q < len(by_queue) and by_queue[q].queued_at <= a:
            active.append(by_queue[q])
            q += 1
        active = [b for b in active if b.finished_at is None or a < b.finished_at]
        yield a, b, state, active


def _with_topic(
    item: WorkItem, topic: Topic, result: Result, rules: LabelRules | None = None
) -> list[Span]:
    start, end = result.cycle_start, result.cycle_end
    inferred: set[int] = set()
    rnd, had_gate = 1, False
    prev_kind: str | None = None
    labels = []
    mismatch = 0
    states = [s.at for s in item.states]
    for a, b, state, active in _sweep(topic, start, end, rules, inferred, states):
        kind = _ado_override(item, a)
        flags: tuple[str, ...] = ()
        if kind is None:
            ado = _ado_state_at(item, a)
            kind = _label(state, active, a, had_gate, _reopened_at(item, a))
            if kind in AUTHOR_KINDS and prev_kind in ROUND_BREAKERS:
                rnd += 1
            if kind in GATE_KINDS:
                had_gate = True
                if a in inferred and prev_kind in AUTHOR_KINDS:
                    flags = ("inferred_patchset",)
            if (kind in AUTHOR_KINDS and ado == "Resolved") or (
                kind in GATE_KINDS and ado == "Active"
            ):
                mismatch += b - a
        if kind in ("close_lag", "closed_interim"):
            had_gate = True  # author time after a close is rework
        missing = tuple(state.missing()) if kind in CI_WAIT_KINDS else ()
        labels.append(Span(kind, rnd, a, b, flags, missing))
        prev_kind = kind
    result.metrics["ado_mismatch_s"] = mismatch // SECOND
    activity = [e.at for c in topic.changes for e in c.events]
    for b in topic.builds:
        activity += [t for t in (b.queued_at, b.started_at, b.finished_at) if t is not None]
    first_event = min(activity, default=None)
    if first_event is not None and first_event < start:
        result.metrics["activity_before_active_s"] = (start - first_event) // SECOND
        result.flags.add("activity_before_active")
    spans = _merge_intervals(labels)
    # The inferred flag marks the gate span that the non-WIP upload opened; move it to
    # the rework span that ended there, which is the one whose end is a guess.
    fixed: list[Span] = []
    for span in spans:
        if "inferred_patchset" in span.flags and fixed and fixed[-1].kind in AUTHOR_KINDS:
            prev = fixed.pop()
            fixed.append(replace(prev, flags=("inferred_patchset",)))
            span = replace(span, flags=())
        fixed.append(span)
    return fixed


def label_spans(topic: Topic, rules: LabelRules, end: int) -> list[LabelSpan]:
    """One timeline per CI label of the topic, from its first event up to ``end``.

    ``end`` is the work item's cycle end, so a −1 is resolved as in the item's own spans.
    A label has no slice while no pending change needs it, or while it only lacks votes on
    WIP changes and no build runs for it: nobody waits for CI then.
    """
    start = min((e.at for c in topic.changes for e in c.events), default=end)
    if start >= end:
        return []
    names = sorted({x for c in topic.changes for x in rules.required(c.repo, c.branch)})
    lanes: dict[str, list[LabelSpan]] = {name: [] for name in names}
    for a, b, state, active in _sweep(topic, start, end, rules, set()):
        assert state.required is not None
        current = [x for x in active if state.tests_current(x)]
        missing = state.missing()
        for name, lane in lanes.items():
            needing = [n for n in state.pending() if name in state.required[n]]
            if not needing:
                continue
            lacking = tuple(n for n, label in missing if label == name)
            kind = _label_kind(state, current, a, name, lacking)
            if kind is None:
                continue
            last = lane[-1] if lane else None
            if last and (last.kind, last.end) == (kind, a):
                lane[-1] = replace(last, end=b, missing=_union(last.missing, lacking))
            else:
                lane.append(LabelSpan(name, kind, a, b, lacking))
    return [span for lane in lanes.values() for span in lane]


def _label_kind(
    state: _TopicState, current: list[Build], t: int, name: str, lacking: tuple[int, ...]
) -> str | None:
    """The state of one needed label, in the order the span rules use."""
    if not lacking:
        return "passed"
    failure = state.failure(name)
    if failure == "rework":
        return "rework"
    phase = _build_phase([b for b in current if b.may_set(frozenset({name}))], t)
    if phase:
        return phase
    if failure is not None:
        return "ci_retry" if failure == "retry" else "ci_failed"
    return None if all(state.changes[n].wip for n in lacking) else "ci_wait"


def _split_close_lag(
    item: WorkItem, topic: Topic, spans: list[Span], nightlies: tuple[Nightly, ...] | None
) -> list[Span]:
    """Split a verified Bug's close lag at the first nightly that contains its changes."""
    out: list[Span] = []
    for span in spans:
        if span.kind != "close_lag":
            out.append(span)
            continue
        point, flag = _nightly_point(topic, span, nightlies)
        if flag is not None:
            out.append(Span("close_lag", span.round, span.start, span.end, (*span.flags, flag)))
            continue
        flags = span.flags
        if point is None:
            point = span.end
            if _ado_state_at(item, span.end) == "Closed":
                flags = (*flags, "closed_before_nightly")
        if point > span.start:
            out.append(Span("nightly_wait", span.round, span.start, point, flags))
        if point < span.end:
            out.append(Span("verify_wait", span.round, point, span.end, span.flags))
    return out


def _nightly_point(
    topic: Topic, span: Span, nightlies: tuple[Nightly, ...] | None
) -> tuple[int | None, str | None]:
    """When a usable nightly first had every change merged by the span's end.

    Returns (moment, None), (None, None) when no nightly had them by then, or
    (None, flag) when the data can't tell. The moment is never before the span: a nightly
    that finished during an earlier part of the cycle leaves only verification.
    """
    if nightlies is None:
        return None, "no_nightly_data"
    merged_at: dict[int, int] = {}
    for change in topic.changes:
        events = [e for e in change.events if e.at < span.end]
        merges = [e.at for e in events if e.kind == "merged"]
        # A change abandoned and later restored still counts once it merges.
        ended = [e.kind for e in events if e.kind in ("merged", "abandoned")]
        if ended[-1:] == ["merged"]:
            merged_at[change.number] = merges[0]
    needed = merged_at.keys()
    last_merge = max(merged_at.values())
    # A nightly that finished before the last merge can't contain it, whatever is unknown.
    usable = sorted(
        (n.finished_at, n.id, n)
        for n in nightlies
        if n.usable and last_merge <= n.finished_at <= span.end
    )
    maybe: int | None = None
    for finished_at, _, nightly in usable:
        point = max(finished_at, span.start)
        if needed <= nightly.changes:
            return (point, None) if maybe in (None, point) else (None, "nightly_unknown")
        if maybe is None and needed <= nightly.changes | nightly.unknown:
            maybe = point
    return None, None if maybe is None else "nightly_unknown"


def compute_item(item: WorkItem, data: Input, prefix: str = DECOMPOSITION_PREFIX) -> Result:
    result = Result(item, cutoff=data.cutoff(item.id), label_rules=data.label_rules(item.id))
    topics = data.topics_of(item.id)
    result.activity = item.activity(bool(topics), prefix)
    if result.activity == "decomposition" and topics:
        result.flags.add("decomposition_with_topic")
    if not _bounds(item, data.cutoff(item.id), result):
        return result
    result.topics = topics
    if not result.topics:
        result.flags.add("ado_only")
        result.spans = _ado_only(item, result)
    else:
        topic = _critical_topic(result.topics, result.cycle_end)
        result.critical_topic = topic.id
        if len(result.topics) > 1:
            result.flags.add("multi_topic")
        if any(len(set(t.wi_ids)) > 1 for t in result.topics):
            result.flags.add("shared_topic")
        result.spans = _with_topic(item, topic, result, result.label_rules)
        if item.type == "Bug" and item.srs_linked:
            nightlies = data.nightlies_of(item.id)
            result.spans = _split_close_lag(item, topic, result.spans, nightlies)
    result.metrics["rounds"] = max((s.round for s in result.spans), default=0)
    validate(result)
    return result


def compute(data: Input, prefix: str = DECOMPOSITION_PREFIX) -> list[Result]:
    return [
        compute_item(item, data, prefix)
        for item in sorted(data.work_items.values(), key=lambda w: w.id)
    ]


class PartitionError(AssertionError):
    """Spans do not account for the cycle exactly once."""


def validate(result: Result) -> None:
    """Conservation check: spans are contiguous, positive and cover the whole cycle."""
    if result.cycle_start is None:
        if result.spans:
            raise PartitionError(f"work item {result.item.id}: spans without a cycle")
        return
    if result.cycle_start == result.cycle_end:
        if result.spans:
            raise PartitionError(f"work item {result.item.id}: spans in an empty cycle")
        return
    cursor = result.cycle_start
    for span in result.spans:
        if span.start != cursor or span.end <= span.start or span.kind not in SPAN_KINDS:
            raise PartitionError(f"work item {result.item.id}: bad span {span} at {cursor}")
        cursor = span.end
    if cursor != result.cycle_end:
        raise PartitionError(
            f"work item {result.item.id}: spans end at {cursor}, cycle at {result.cycle_end}"
        )
