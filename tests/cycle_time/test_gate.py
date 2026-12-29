"""What the CI gate cost a topic and what a gate twice as fast would have saved."""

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


def test_a_failed_round_ends_when_the_author_knows():
    second = [upload(24, 2), vote(25, 2)]
    failed = run(10, 10, 18, "fail")
    assert saved([upload(10, 1), *second], [failed], 26) == (4, 4)
    # A reviewer objected after the failure, perhaps because of it.
    assert saved([upload(10, 1), vote(22, -1), *second], [failed], 26) == (0, 4)
    # A CI vote fails a round too.
    red = vote(18, -1, label="Verified")
    assert saved([upload(10, 1), red, *second], [run(10, 10, 18)], 26) == (4, 4)


def test_a_new_upload_that_ci_did_not_cause_saves_nothing():
    second = [upload(24, 2), vote(25, 2)]
    passed = run(10, 10, 18)
    assert saved([upload(10, 1), *second], [passed], 26) == (0, 0)
    assert saved([upload(10, 1), vote(12, -1), *second], [passed], 26) == (0, 0)
    assert saved([upload(10, 1), vote(20, -1), *second], [passed], 26) == (0, 4)


def test_parallel_sessions_count_once_and_reruns_add_up():
    events = [upload(10, 1), vote(11, 2)]
    assert saved(events, [run(12, 12, 16), run(12, 13, 18)], 20) == (3, 3)
    assert saved(events, [run(12, 12, 14, "infra"), run(15, 15, 19)], 20) == (3, 3)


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
