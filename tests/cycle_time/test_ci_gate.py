"""What the CI gate cost a topic and what a gate twice as fast would have saved."""

import random

import pytest

from workflow_automations.cycle_time import model
from workflow_automations.cycle_time.gate import measure

HOUR = 3600 * model.SECOND
DAY = model.parse_time("2026-11-03T00:00:00Z", "")


def at(hours):
    return model.format_time(int(DAY + hours * HOUR))


def upload(hours, patchset, **extra):
    return {"at": at(hours), "kind": "patchset", "patchset": patchset, **extra}


def vote(hours, value, **extra):
    return {"at": at(hours), "kind": "vote", "value": value, "reviewer": "p-1", **extra}


def run(queued, started, finished, result="pass", **extra):
    times = {"queued_at": at(queued), "started_at": at(started), "finished_at": at(finished)}
    return times | {"result": result, **extra}


def gate(events, builds, merged, second=None):
    """Hours and shares for one change (or two), merged at ``merged``."""
    changes = [{"number": 1, "repo": "r", "branch": "m", "events": [*events]}]
    if second is not None:
        changes.append({"number": 2, "repo": "r", "branch": "m", "events": [*second]})
    for change in changes:
        if change["events"][-1]["kind"] != "abandoned":
            change["events"].append({"at": at(merged), "kind": "merged"})
    states = [
        {"rev": 1, "state": "Active", "at": at(0)},
        {"rev": 2, "state": "Closed", "at": at(200)},
    ]
    data = model.load(
        {
            "schema": model.SCHEMA,
            "version": 1,
            "as_of": at(300),
            "work_items": [{"id": 1, "type": "Task", "team": "A", "title": "", "states": states}],
            "topics": [
                {
                    "id": "t",
                    "name": "t",
                    "wi_ids": [1],
                    "changes": changes,
                    "builds": [{"id": i, **b} for i, b in enumerate(builds, start=1)],
                }
            ],
        }
    )
    return measure(data.topics["t"], int(DAY + merged * HOUR))


def saved(*args, **kwargs):
    found = gate(*args, **kwargs)
    return found.saved_least / HOUR, found.saved_most / HOUR


def test_a_reviewer_who_answers_after_ci_may_or_may_not_have_waited_for_it():
    assert saved([upload(10, 1), vote(19, 2)], [run(10, 12, 18)], 20) == (0, 4)


def test_ci_after_the_approval_is_saved_for_certain():
    # Queued when the reviewer approved: 8 hours of session, 4 of them for nothing.
    assert saved([upload(10, 1), vote(11, 2)], [run(11, 13, 19)], 20) == (4, 4)


def test_a_reviewer_in_the_middle_takes_part_of_it():
    # CI would have ended at 14; the reviewer answered at 16, CI at 18.
    assert saved([upload(10, 1), vote(16, 2)], [run(10, 10, 18)], 20) == (2, 4)


def test_every_approval_counts_in_a_topic_of_two_changes():
    first, second = [upload(10, 1), vote(11, 2)], [upload(10, 1), vote(17, 2)]
    assert saved(first, [run(10, 10, 18)], 20, second) == (1, 4)


def test_a_withdrawn_approval_does_not_count():
    events = [upload(10, 1), vote(11, 2), vote(12, 0), vote(17, 2)]
    assert saved(events, [run(10, 10, 18)], 20) == (1, 4)


def test_a_failed_round_may_have_ended_when_the_author_knew():
    second = [upload(24, 2), vote(25, 2)]
    failed = run(10, 10, 18, "fail")
    assert saved([upload(10, 1), *second], [failed], 26) == (0, 4)
    # A reviewer objected after the failure, perhaps because of it.
    assert saved([upload(10, 1), vote(22, -1), *second], [failed], 26) == (0, 4)
    # A CI vote fails a round too.
    red = vote(18, -1, label="Verified")
    assert saved([upload(10, 1), red, *second], [run(10, 10, 18)], 26) == (0, 4)


def test_a_new_upload_that_ci_did_not_cause_saves_nothing():
    second = [upload(24, 2), vote(25, 2)]
    passed = run(10, 10, 18)
    assert saved([upload(10, 1), *second], [passed], 26) == (0, 0)
    assert saved([upload(10, 1), vote(12, -1), *second], [passed], 26) == (0, 0)
    assert saved([upload(10, 1), vote(20, -1), *second], [passed], 26) == (0, 4)


def test_parallel_sessions_count_once_and_reruns_may_have_waited_for_a_person():
    events = [upload(10, 1), vote(11, 2)]
    assert saved(events, [run(12, 12, 16), run(12, 13, 18)], 20) == (3, 3)
    assert saved(events, [run(12, 12, 14, "infra"), run(15, 15, 19)], 20) == (2, 3)


def test_sessions_are_split_into_queue_and_run():
    found = gate([upload(10, 1), vote(11, 2)], [run(10, 12, 18), run(30, 31, 32)], 20)
    assert [x / HOUR for x in (*found.queues, *found.runs, *found.sessions)] == [2, 6, 8]


@pytest.mark.parametrize(
    ("tested", "hours"),
    [
        (None, 5),
        ({"1": 1}, 5),
        ({"1": 2}, 0),  # it tests the new patchset already
        ({"2": 1}, 0),  # the other change didn't move
    ],
)
def test_run_time_after_a_newer_upload_is_spent_on_a_replaced_patchset(tested, hours):
    extra = {} if tested is None else {"tested": tested}
    first = [upload(10, 1), upload(13, 2), vote(19, 2)]
    found = gate(first, [run(10, 11, 18, **extra)], 20, [upload(9, 1), vote(19, 2)])
    assert found.replaced / HOUR == hours


def test_a_run_that_started_after_the_replacement_is_wasted_whole():
    found = gate([upload(10, 1), upload(13, 2), vote(19, 2)], [run(10, 15, 18)], 20)
    assert found.replaced / HOUR == 3


def test_a_run_of_a_patchset_that_was_replaced_before_it_was_queued_is_wasted_whole():
    late = run(14, 14, 18, tested={"1": 1})
    found = gate([upload(10, 1), upload(13, 2), vote(19, 2)], [late], 20)
    assert (found.replaced / HOUR, found.saved_most) == (4, 0)


@pytest.mark.parametrize(
    ("approved", "builds", "merged", "least"),
    [
        (20, [run(10, 10, 18), run(25, 25, 26)], 26.5, 0.5),  # asked for after the approval
        (20, [run(10, 10, 18), run(20, 20, 22)], 22.5, 1),
        (11, [run(10, 10, 18), run(17, 17, 19)], 20, 1),  # nothing links the two
        (11, [run(10, 10, 18, "infra"), run(18, 18, 20)], 21, 1),
        (20, [run(10, 10, 12, "fail"), run(12, 12, 14), run(20, 20, 22)], 22.5, 1),
        (11, [run(10, 10, 14), run(13, 13, 18, "canceled")], 20, 2),  # answered nobody
    ],
)
def test_at_least_counts_only_what_the_last_session_would_give_back(
    approved, builds, merged, least
):
    found = gate([upload(10, 1), vote(approved, 2)], builds, merged)
    assert found.saved_least / HOUR == least <= found.saved_most / HOUR


def test_without_a_known_approval_nothing_is_certain():
    ci = [run(10, 10, 18)]
    assert saved([upload(10, 1)], ci, 60) == (0, 4)
    assert saved([upload(10, 1), vote(59, 1)], ci, 60) == (0, 4)
    wip = [upload(10, 1), vote(11, 2), {"at": at(12), "kind": "wip"}]
    assert saved([*wip, {"at": at(30), "kind": "ready"}], ci, 31) == (0, 4)
    given_up = [upload(10, 1), vote(11, 2), {"at": at(12), "kind": "abandoned"}]
    assert saved([*given_up, {"at": at(30), "kind": "restored"}], ci, 31) == (0, 4)


def test_a_session_counts_in_the_round_it_ends_in_when_its_change_still_waits():
    first = [upload(10, 1), vote(11.5, 2)]
    second = [upload(11, 1), vote(11.5, 2)]
    long, short = run(10, 10, 18, tested={"1": 1}), run(11, 11, 12, tested={"2": 1})
    assert saved(first, [long, short], 18.5, second) == (4, 4)


def test_nobody_waits_for_the_session_of_a_change_that_was_given_up():
    first = [upload(10, 1), vote(10.5, 2)]
    second = [upload(10, 1), {"at": at(11), "kind": "abandoned"}]
    both, alone = run(10, 10, 18, tested={"1": 1, "2": 1}), run(11, 11, 14, tested={"1": 1})
    assert saved(first, [both, alone], 18.5, second) == (1.5, 4)
    assert saved(first, [alone], 18.5, second) == (1.5, 1.5)
    # A change given up long before the build has no part in it.
    early = [upload(5, 1), {"at": at(6), "kind": "abandoned"}]
    assert saved(first, [run(11, 11, 14)], 18.5, early) == (1.5, 1.5)
    # Without the tested changes the long one may have been the one that mattered.
    both, alone = run(10, 10, 18), run(11, 11, 14)
    assert saved(first, [both, alone], 18.5, second) == (1.5, 4)


def test_any_of_several_unsure_sessions_may_have_been_the_last():
    first = [upload(10, 1), vote(11, 2)]
    second = [upload(10, 1), vote(11, 2), {"at": at(20), "kind": "abandoned"}]
    builds = [run(10, 10, 18), run(10, 10, 24), run(20, 20, 23)]
    assert saved(first, builds, 24.5, second)[0] == 1.5


def test_a_canceled_session_hides_no_unsure_one():
    first = [upload(10, 1), vote(11, 2)]
    second = [upload(10, 1), vote(11, 2), {"at": at(17.5), "kind": "abandoned"}]
    one, both = {"1": 1}, {"1": 1, "2": 1}
    builds = [
        run(10, 10, 18, tested=one),
        run(10, 10, 24, "canceled", tested=one),
        run(10, 10, 22, tested=both),
        run(17, 17, 17.9, tested=both),
    ]
    assert saved(first, builds, 25, second)[0] == pytest.approx(0.55)


def test_a_merge_takes_an_abandoned_change_back():
    events = [upload(10, 1), vote(11, 2), {"at": at(12), "kind": "abandoned"}]
    merge = {"at": at(20), "kind": "merged"}
    builds = [run(10, 10, 18, tested={"1": 1})]
    assert saved([*events, merge], builds, 20)[1] == 4


@pytest.mark.parametrize(
    ("events", "least"),
    [
        ([vote(12, -1, reviewer="p-2"), vote(30, 0, reviewer="p-2")], 0),  # an open objection
        ([vote(30, 2, reviewer="p-2")], 0),
        ([vote(17, 2, reviewer="p-2")], 1),
        ([{"at": at(12), "kind": "abandoned"}, {"at": at(13), "kind": "restored"}], 4),
        ([{"at": at(12), "kind": "wip"}, {"at": at(16), "kind": "ready"}], 2),
    ],
)
def test_the_last_approval_decides(events, least):
    history = [upload(10, 1), vote(11, 2), *events]
    assert saved(history, [run(10, 10, 18)], 31) == (least, 4)


def test_a_round_of_another_change_adds_nothing_certain():
    first = [upload(10, 1), vote(17, 2)]
    second = [upload(10, 1), upload(13, 2), vote(13.5, 2)]
    builds = [run(10, 10, 12, "fail", tested={"2": 1}), run(13, 13, 14, tested={"2": 2})]
    assert saved(first, builds, 17.5, second) == (0, 1.5)


def test_a_topic_without_an_upload_in_the_data_saves_nothing():
    assert saved([vote(11, 2)], [run(10, 10, 18)], 20) == (0, 0)


def test_at_least_is_never_more_than_at_most():
    for seed in range(400):
        rng = random.Random(seed)
        events, hour, patchset = [upload(10, 1)], 10, 1
        for _ in range(rng.randint(0, 5)):
            hour += rng.randint(1, 6)
            if rng.random() < 0.3:
                patchset += 1
                events.append(upload(hour, patchset))
            else:
                extra = {"label": "Verified"} if rng.random() < 0.3 else {}
                events.append(vote(hour, rng.choice([-2, -1, 1, 2]), **extra))
        builds = []
        for _ in range(rng.randint(1, 4)):
            queued = rng.randint(10, hour + 3)
            started = queued + rng.randint(0, 2)
            result = rng.choice(["pass", "fail", "infra"])
            builds.append(run(queued, started, started + rng.randint(1, 8), result))
        least, most = saved(events, builds, hour + 12)
        assert 0 <= least <= most, seed
