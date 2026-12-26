"""Split an SRS's specify stage (L2) into review, gate and drafting time (CT-017).

The design is docs/specs/value-stream.md#stages; the rules are in
docs/specs/cycle-time.md#span-rules ("Specify stage"). The span engine can't run on the SRS
itself: it takes a cycle's bounds from the item's own ADO states, and an SRS stays Proposed
while its spec is written. So the bounds come from L2 (srs.py), and inside them:

- each of the SRS's spec topics runs through the engine's change-level rules with an empty
  CI label set, so an approved change with nothing left to vote is ``submit_wait``, not
  ``unattributed``;
- gate holds come from the stage events (``gate_queued`` until ``gate_decided`` or
  ``gate_cleared``) and win where they overlap review;
- what is neither is ``drafting``: author time, and the wait for readiness after a merge.

The spans partition L2 exactly, like a cycle's spans partition the cycle.
"""

from __future__ import annotations

from dataclasses import dataclass

from workflow_automations.cycle_time import events as stage_events
from workflow_automations.cycle_time.model import Input, LabelRules, StateEntry, Topic, WorkItem
from workflow_automations.cycle_time.spans import AUTHOR_KINDS, Result, _with_topic

DRAFTING = "drafting"
GATE_HOLD = "gate_hold"
# Review-side kinds of the engine, in the order that wins when two spec topics of one SRS
# wait on different things at once: the step furthest from submit holds the spec longest.
REVIEW_KINDS = (
    "review_wait",
    "ci_failed",
    "ci_retry",
    "ci_queue",
    "ci_run",
    "unattributed",
    "submit_wait",
)
SPECIFY_KINDS = (DRAFTING, *REVIEW_KINDS, GATE_HOLD)
APPROXIMATE = "approximate"
# No CI label is required on a spec change: spec changes are decoupled from the code
# validation pipelines, so approval alone makes a change ready to submit.
_NO_LABELS = LabelRules(())


class SpecifyError(AssertionError):
    """The specify spans do not account for L2 exactly once."""


@dataclass(frozen=True)
class SpecSpan:
    kind: str
    round: int
    start: int
    end: int
    flags: tuple[str, ...] = ()

    @property
    def duration(self) -> int:
        return self.end - self.start


@dataclass(frozen=True)
class SpecifySplit:
    start: int
    end: int
    spans: tuple[SpecSpan, ...]
    topics: tuple[str, ...] = ()  # spec topics with an event inside L2
    flags: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Hold:
    start: int
    end: int
    flags: tuple[str, ...]


def spec_topics(data: Input, srs_id: int, uid: str) -> list[Topic]:
    """Spec topics that name the SRS by ADO ID or, before it has one, by ``Spec-Item:``."""
    return [
        t
        for t in sorted(data.topics.values(), key=lambda t: t.id)
        if t.role == "spec" and (srs_id in t.srs_ids or uid in t.srs_uids)
    ]


def gate_holds(events: stage_events.Events, uid: str, start: int, end: int) -> list[_Hold]:
    """Gate holds of the uid clipped to [start, end].

    A hold runs from the first ``gate_queued`` that no hold covers to the next
    ``gate_decided`` or ``gate_cleared``; another ``gate_queued`` inside it (new digests)
    continues it. A hold still running at ``end`` ends there. A bound that comes from an
    ``observed`` event is flagged ``approximate``; a bound clipped to L2 is exact.
    A hold that a ``gate_cleared`` ends is also flagged ``cleared``.
    """
    holds: list[_Hold] = []
    begin: stage_events.Event | None = None
    for event in events.of(uid, stage_events.GATE_KINDS):
        if event.at > end:
            break  # a decision or clear at exactly ``end`` still ends its hold
        if event.kind == "gate_queued":
            begin = begin or event
            continue
        if begin is None:
            continue  # nothing held: a decision or clear without a queue ends nothing
        holds.append(_clip(begin, event, start, end))
        begin = None
    if begin is not None:
        holds.append(_clip(begin, None, start, end))
    return [h for h in holds if h.end > h.start]


def _clip(
    begin: stage_events.Event, finish: stage_events.Event | None, start: int, end: int
) -> _Hold:
    flags: list[str] = []
    lo = max(begin.at, start)
    if begin.at >= start and begin.at_source == "observed":
        flags.append(APPROXIMATE)
    hi = end if finish is None else min(finish.at, end)
    if finish is not None and finish.at_source == "observed" and APPROXIMATE not in flags:
        flags.append(APPROXIMATE)
    if finish is not None and finish.kind == "gate_cleared":
        flags.append("cleared")
    return _Hold(lo, hi, tuple(flags))


def _topic_kinds(topic: Topic, srs_id: int, start: int, end: int) -> list[tuple[int, int, str]]:
    """The engine's labels for one spec topic over [start, end], as (start, end, kind).

    The SRS stands in as a work item that is Active for all of L2, so no ADO state
    overrides a label; the topic alone says what the spec waits on.
    """
    item = WorkItem(srs_id, "Requirement", "", "", (StateEntry(0, "Active", start),))
    result = Result(item, cycle_start=start, cycle_end=end, cutoff=end)
    return [(s.start, s.end, s.kind) for s in _with_topic(item, topic, result, _NO_LABELS)]


def _at(labels: list[tuple[int, int, str]], t: int) -> str | None:
    return next((kind for a, b, kind in labels if a <= t < b), None)


def split(
    data: Input,
    srs_id: int,
    uid: str,
    start: int,
    end: int,
    events: stage_events.Events,
    flags: tuple[str, ...] = (),
) -> SpecifySplit:
    """Partition L2 = [start, end] of one SRS into specify spans."""
    topics = [
        t
        for t in spec_topics(data, srs_id, uid)
        if any(e.at < end for c in t.changes for e in c.events)
    ]
    per_topic = [_topic_kinds(t, srs_id, start, end) for t in topics] if end > start else []
    holds = gate_holds(events, uid, start, end)
    cuts = {start, end}
    for labels in per_topic:
        cuts |= {x for a, b, _ in labels for x in (a, b)}
    cuts |= {x for h in holds for x in (h.start, h.end)}
    order = {kind: i for i, kind in enumerate(REVIEW_KINDS)}
    spans: list[SpecSpan] = []
    rnd = 1
    last_hold: _Hold | None = None
    for a, b in zip(sorted(cuts), sorted(cuts)[1:], strict=False):
        hold = next((h for h in holds if h.start <= a < h.end), None)
        kinds = [_at(labels, a) for labels in per_topic]
        if hold is not None:
            kind, span_flags = GATE_HOLD, hold.flags
        else:
            review = [k for k in kinds if k in order]
            kind = min(review, key=order.__getitem__) if review else DRAFTING
            span_flags = ()
        same_hold = kind != GATE_HOLD or hold is last_hold  # a new hold is its own span
        last_hold = hold
        if spans and spans[-1].kind == kind and spans[-1].flags == span_flags and same_hold:
            last = spans[-1]
            spans[-1] = SpecSpan(kind, last.round, last.start, b, last.flags)
            continue
        if (
            kind == DRAFTING
            and spans
            and spans[-1].kind != DRAFTING
            and any(k in AUTHOR_KINDS for k in kinds)
        ):
            # The author rewrites the spec after review or a hold: a new round, as in a
            # cycle. Waiting for readiness after a merge is not one.
            rnd += 1
        spans.append(SpecSpan(kind, rnd, a, b, span_flags))
    result = SpecifySplit(start, end, tuple(spans), tuple(t.id for t in topics), flags)
    validate(result)
    return result


def validate(result: SpecifySplit) -> None:
    """Conservation check: contiguous, positive spans of known kinds that cover L2."""
    cursor = result.start
    for span in result.spans:
        if span.start != cursor or span.end <= span.start or span.kind not in SPECIFY_KINDS:
            raise SpecifyError(f"bad specify span {span} at {cursor}")
        cursor = span.end
    if cursor != result.end:
        raise SpecifyError(f"specify spans end at {cursor}, L2 at {result.end}")
