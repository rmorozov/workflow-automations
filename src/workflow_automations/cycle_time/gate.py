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
        ready = all(c.approved and not c.wip for c in pending.values())
        if ready and not held:
            found = event.at
        held = ready
    return found if held else None


def _replaced_at(topic: Topic, build: Build) -> int | None:
    """When a newer patchset of a tested change came; of any change when the build names none."""
    return min(
        (
            e.at
            for c in topic.changes
            for e in c.events
            if e.kind == "patchset"
            if (
                e.at > build.queued_at
                if build.tested is None
                else c.number in build.tested and (e.patchset or 0) > build.tested[c.number]
            )
        ),
        default=None,
    )


def _wasted(topic: Topic, build: Build) -> int:
    since = _replaced_at(topic, build)
    if since is None or build.started_at is None or build.finished_at is None:
        return 0
    return max(0, build.finished_at - max(build.started_at, since))


def _sooner(build: Build, others: list[Build]) -> int:
    """How much earlier a session ends when it takes half as long.

    A re-run also starts earlier when the failed session it follows does. Every other session
    keeps the time it was queued at: it may have waited for a person.
    """
    assert build.finished_at is not None
    failed = [
        b
        for b in others
        if b.result in ("fail", "infra") and (b.finished_at or 0) <= build.queued_at
    ]
    before = max(failed, key=lambda b: b.finished_at or 0, default=None)
    shift = 0 if before is None else _sooner(before, [b for b in others if b is not before])
    return shift + (build.finished_at - build.queued_at) // 2


def _least_after_failure(own: list[Build], red: list[int]) -> int:
    """The author knew at the first failure that no later session took back."""
    failed = [
        b
        for b in own
        if b.result == "fail"
        and not any(o.result == "pass" and o.queued_at >= (b.finished_at or 0) for o in own)
    ]
    if not failed and red:
        # The build passed and CI voted against it: the vote follows the last session before it.
        done = [b for b in own if (b.finished_at or 0) <= min(red)]
        failed = [max(done, key=lambda b: b.finished_at or 0)] if done else []
    return min((_sooner(b, [o for o in own if o is not b]) for b in failed), default=0)


def measure(topic: Topic, end: int) -> Gate:
    """The gate of a topic that was completely merged at ``end``."""
    builds = [b for b in topic.builds if b.queued_at < end and b.finished_at is not None]
    events = [e for c in topic.changes for e in c.events if e.at <= end]
    uploads = sorted({e.at for e in events if e.kind == "patchset"})
    # Nobody waits for the result of a patchset that is no longer the current one.
    awaited = []
    for build in builds:
        since = _replaced_at(topic, build)
        if since is None or since >= (build.finished_at or 0):
            awaited.append(build)
    least, decisive = 0, []
    for start, until in zip(uploads, [*uploads[1:], end], strict=True):
        # A session belongs to the round it ends in: it may test a change that wasn't uploaded.
        own = [b for b in awaited if start < (b.finished_at or 0) <= until]
        if not own:
            continue
        ready = max(b.finished_at or 0 for b in own)
        if until == end:
            decisive += own
            approved = _approved_at(topic, end)
            if approved is not None:  # else something unseen held it up
                sooner = max(
                    (b.finished_at or 0) - _sooner(b, [o for o in own if o is not b]) for b in own
                )
                least += max(0, ready - max(approved, start, sooner))
            continue
        votes = [e for e in events if e.kind == "vote" and start <= e.at < until]
        votes = [e for e in votes if (e.value or 0) < 0]
        objections = [e.at for e in votes if e.label == REVIEW_LABEL]
        red = [e.at for e in votes if e.label != REVIEW_LABEL]
        if red or any(b.result == "fail" for b in own):
            decisive += own
            if not objections:  # else the author may have uploaded because of the reviewer
                least += _least_after_failure(own, red)
        elif objections and max(objections) >= ready:
            decisive += own
    most = _busy(decisive) // 2
    return Gate(
        queues=tuple(b.started_at - b.queued_at for b in builds if b.started_at is not None),
        runs=tuple(
            b.finished_at - b.started_at
            for b in builds
            if b.started_at is not None and b.finished_at is not None
        ),
        sessions=tuple((b.finished_at or 0) - b.queued_at for b in builds),
        replaced=sum(_wasted(topic, b) for b in builds),
        saved_least=min(least, most),
        saved_most=most,
    )
