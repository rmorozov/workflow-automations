"""What the CI gate cost one work item, and what a faster gate could have saved it (CT-037).

The rules are in docs/specs/cycle-time.md#ci-gate-by-period. A **round** runs from one upload to
the next one, or to the merge. The author, the reviewers and CI work at the same time in it, so
the longest of them decides, and a shorter gate saves nothing while a reviewer is still to
answer. History can't say whether that reviewer waited for CI first. So there are two answers:
the least, when nobody waited for CI, and the most, when everybody did.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from workflow_automations.cycle_time.model import REVIEW_LABEL, Build, Topic
from workflow_automations.cycle_time.spans import _apply, _TopicState


@dataclass(frozen=True)
class Gate:
    """All times in microseconds. A run is one build of the critical topic before its merge."""

    queues: tuple[int, ...]
    runs: tuple[int, ...]
    sessions: tuple[int, ...]  # from queued to finished
    replaced: int  # run time spent after a newer patchset had replaced the tested one
    saved_least: int  # how much earlier the merge with sessions half as long
    saved_most: int


def _busy(builds: Iterable[Build]) -> int:
    """Time during which at least one of the builds was queued or running."""
    total, until = 0, None
    for build in sorted(builds, key=lambda b: b.queued_at):
        end = build.finished_at
        assert end is not None
        if until is None or build.queued_at > until:
            total, until = total + end - build.queued_at, end
        elif end > until:
            total, until = total + end - until, end
    return total


def _approved_at(topic: Topic, end: int) -> int | None:
    """When the last approval came that let every pending change merge."""
    state = _TopicState()
    found, held = None, False
    events = sorted((e for c in topic.changes for e in c.events if e.at <= end), key=lambda e: e.at)
    for event in events:
        _apply(state, event, set())
        pending = state.pending()
        if not pending:
            continue  # the last merge withdraws no approval
        ready = all(c.approved for c in pending.values())
        if ready and not held:
            found = event.at
        held = ready
    return found if held else None


def _replaced(topic: Topic, build: Build) -> int:
    if build.started_at is None or build.finished_at is None:
        return 0
    newer = [
        e.at
        for c in topic.changes
        for e in c.events
        if e.kind == "patchset" and e.at > build.queued_at
        if build.tested is None
        or (c.number in build.tested and (e.patchset or 0) > build.tested[c.number])
    ]
    if not newer:
        return 0
    return max(0, build.finished_at - max(build.started_at, min(newer)))


def measure(topic: Topic, end: int) -> Gate:
    """The gate of a topic that was completely merged at ``end``."""
    builds = [b for b in topic.builds if b.queued_at < end and b.finished_at is not None]
    events = [e for c in topic.changes for e in c.events if e.at <= end]
    uploads = sorted({e.at for e in events if e.kind == "patchset"})
    least = most = 0
    for start, until in zip(uploads, [*uploads[1:], end], strict=True):
        own = [b for b in builds if start <= b.queued_at < until and (b.finished_at or 0) <= until]
        if not own:
            continue
        half = _busy(own) // 2
        ready = max(b.finished_at or 0 for b in own)
        if until == end:
            answer = _approved_at(topic, end)
        else:
            votes = [e for e in events if e.kind == "vote" and start <= e.at < until]
            objections = [e.at for e in votes if e.label == REVIEW_LABEL and (e.value or 0) < 0]
            answer = max(objections, default=None)
            failed = any(b.result == "fail" for b in own) or any(
                e.label != REVIEW_LABEL and (e.value or 0) < 0 for e in votes
            )
            if not failed and (answer is None or answer < ready):
                continue  # neither CI nor a review after it made the author upload again
            if not failed:
                most += half
                continue
        most += half
        # Without an answer from a reviewer only CI held the change up.
        least += half if answer is None else max(answer, ready) - max(answer, ready - half)
    return Gate(
        queues=tuple(b.started_at - b.queued_at for b in builds if b.started_at is not None),
        runs=tuple(
            b.finished_at - b.started_at
            for b in builds
            if b.started_at is not None and b.finished_at is not None
        ),
        sessions=tuple((b.finished_at or 0) - b.queued_at for b in builds),
        replaced=sum(_replaced(topic, b) for b in builds),
        saved_least=least,
        saved_most=most,
    )
