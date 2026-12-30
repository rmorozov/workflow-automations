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
from workflow_automations.cycle_time.spans import REVIVALS, _apply, _TopicState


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
        if event.kind == "restored":
            held = False  # an approval that survived counts from here
        pending = state.pending()
        if not pending:
            continue  # everything merged, or waits as abandoned
        ready = all(c.approved and not c.wip and not c.rejected for c in pending.values())
        again = event.kind == "vote" and event.label == REVIEW_LABEL and event.value == 2
        if ready and (again or not held):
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


def _awaited(topic: Topic, build: Build) -> bool | None:
    """Whether its result still mattered when it came; None when the data can't say.

    A newer patchset of a tested change ends the wait, and so does giving that change up.
    """
    done = build.finished_at or 0
    replaced = _replaced_at(topic, build)
    if replaced is not None and replaced < done:
        return None if build.tested is None and len(topic.changes) > 1 else False
    for change in topic.changes:
        if build.tested is not None and change.number not in build.tested:
            continue
        ends = [e for e in change.events if e.kind in ("abandoned", *REVIVALS)]
        if not ends or ends[-1].kind != "abandoned" or ends[-1].at >= done:
            continue
        if build.tested is None and ends[-1].at <= build.queued_at:
            continue  # the build was asked for without it
        return None if len(topic.changes if build.tested is None else build.tested) > 1 else False
    return True


def _certain(builds: list[Build], start: int, approved: int) -> int:
    """How much earlier the last session after ``start`` would have ended, down to the approval.

    Every session keeps the time it was queued at: it may have waited for a person.
    """
    own = [b for b in builds if (b.finished_at or 0) > start and b.result != "canceled"]
    if not own:
        return 0
    ready = max(b.finished_at or 0 for b in own)
    sooner = max((b.finished_at or 0) - ((b.finished_at or 0) - b.queued_at) // 2 for b in own)
    return max(0, ready - max(approved, start, sooner))


def measure(topic: Topic, end: int) -> Gate:
    """The gate of a topic that was completely merged at ``end``."""
    ended = [b for b in topic.builds if b.queued_at < end and b.finished_at is not None]
    builds = [b for b in ended if (b.finished_at or 0) <= end]
    sure = [b for b in builds if _awaited(topic, b)]
    maybe = [b for b in builds if _awaited(topic, b) is not False]
    events = [e for c in topic.changes for e in c.events if e.at <= end]
    uploads = sorted({e.at for e in events if e.kind == "patchset"})
    decisive = []
    for start, until in zip(uploads, uploads[1:], strict=False):
        # A session belongs to the round it ends in: it may test a change that wasn't uploaded.
        own = [b for b in maybe if start < (b.finished_at or 0) <= until]
        if not own:
            continue
        ready = max(b.finished_at or 0 for b in own)
        negative = [
            e for e in events if e.kind == "vote" and start <= e.at < until and (e.value or 0) < 0
        ]
        if any(b.result == "fail" for b in own) or any(
            e.label != REVIEW_LABEL or e.at >= ready for e in negative
        ):
            decisive += own
    least = 0
    approved = _approved_at(topic, end)
    if uploads:
        last = uploads[-1]
        decisive += [b for b in maybe if (b.finished_at or 0) > last]
        if approved is not None:  # else something unseen held it up
            # Any of the unsure ones may have been the last that mattered.
            ends = (b.finished_at or 0 for b in sure if b.result != "canceled")
            known = max(ends, default=0)
            cuts = {known} | {b.finished_at or 0 for b in maybe if (b.finished_at or 0) > known}
            options = [[b for b in maybe if (b.finished_at or 0) <= cut] for cut in cuts]
            least = min(_certain(some, last, approved) for some in (sure, *options))
    most = _busy(decisive) // 2
    return Gate(
        queues=tuple(b.started_at - b.queued_at for b in ended if b.started_at is not None),
        runs=tuple(
            b.finished_at - b.started_at
            for b in ended
            if b.started_at is not None and b.finished_at is not None
        ),
        sessions=tuple((b.finished_at or 0) - b.queued_at for b in ended),
        replaced=sum(_wasted(topic, b) for b in ended),
        saved_least=min(least, most),  # halves are rounded down one by one
        saved_most=most,
    )
