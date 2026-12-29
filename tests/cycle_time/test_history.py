"""CT-022 in the input: work item history, spec items, merged commits, reverts, spec topics."""

import copy

import pytest
from test_ado_ingest import FIELDS, UID_SRS, FakeAdo
from test_normalize import AS_OF, KINDS, SALT, change, items, land, msg, store  # noqa: F401

from workflow_automations.cycle_time import model
from workflow_automations.cycle_time.ingest import ado, gerrit
from workflow_automations.cycle_time.normalize import Pseudonyms, normalize
from workflow_automations.cycle_time.spans import compute

UID_NEW = "0190b2c4-5e70-7d2e-9f30-415263748596"  # synthetic UUIDv7
SPEC_REPO = "platform/specs"


def land_ado(store, ids=(11, 12, 13, 501, 900)):  # noqa: F811
    ado.land(store, FakeAdo(), ids=ids, fields=FIELDS)


def norm(store, work_items=(), **options):  # noqa: F811
    options.setdefault("ado_fields", FIELDS)
    return normalize(
        store,
        as_of=AS_OF,
        work_items=work_items,
        pseudonyms=Pseudonyms(SALT),
        definitions=KINDS,
        **options,
    )


def spec_change(number, footer, *, day=10, topic=None):
    data = change(number, topic, day=day, footers=(footer,))
    data["project"] = SPEC_REPO
    return data


def revert_of(number, reverted, *, day=20):
    data = change(number, None, day=day, footers=("TFS: #13",))
    for revision in data["revisions"].values():
        revision["commit"]["message"] = (
            f'Revert "Fix"\n\nThis reverts commit {reverted}.\n\nTFS: #13\nChange-Id: I{number}\n'
        )
    return data


def test_landed_history_of_a_task(store):  # noqa: F811
    land_ado(store)
    result = norm(store)
    task = next(w for w in result.data["work_items"] if w["id"] == 11)
    assert task["type"] == "Task" and task["team"] == "Platform\\Kernel"
    assert [s["state"] for s in task["states"]] == ["Proposed", "Active", "Closed"]
    assert "tier" not in task  # unknown: reads as restricted
    assert task["history"] == {
        "created_at": "2026-12-01T09:01:00Z",
        "changes": [
            {"rev": 1, "at": "2026-12-01T09:01:00Z", "field": "iteration",
             "value": "Platform\\Backlog"},
            {"rev": 1, "at": "2026-12-01T09:01:00Z", "field": "rank", "value": None},
            {"rev": 1, "at": "2026-12-01T09:01:00Z", "field": "link", "action": "added",
             "rel": "System.LinkTypes.Hierarchy-Reverse", "target": 501},
            {"rev": 2, "at": "2026-12-02T09:02:00Z", "field": "iteration",
             "value": "Platform\\2027\\R1"},
            {"rev": 3, "at": "2026-12-03T09:03:00Z", "field": "iteration",
             "value": "Platform\\2027\\R2"},
            {"rev": 3, "at": "2026-12-03T09:03:00Z", "field": "tags", "added": ["must-must"]},
            {"rev": 4, "at": "2026-12-04T09:04:00Z", "field": "link", "action": "removed",
             "rel": "System.LinkTypes.Hierarchy-Reverse", "target": 501},
            {"rev": 5, "at": "2026-12-05T09:05:00Z", "field": "rank", "value": 1},
        ],
    }  # fmt: skip
    loaded = model.load(result.data)
    history = loaded.work_items[11].history
    assert history is not None and [c.field for c in history.changes][-1] == "rank"
    assert {r.item.id for r in compute(loaded)} == {11, 12, 13}


def test_spec_items_carry_no_title_and_take_origin_and_uid(store):  # noqa: F811
    land_ado(store)
    result = norm(store, spec_uids={501: UID_SRS})
    specs = {s["id"]: s for s in result.data["spec_items"]}
    assert set(specs) == {501, 900}
    srs = specs[501]
    assert srs["type"] == "Requirement" and srs["uid"] == UID_SRS
    assert srs["origin_at"] == "2026-11-20T00:00:00Z"
    assert srs["origin_kind"] == "Customer email"
    assert specs[900]["history"]["changes"][1] == {
        "rev": 1, "at": "2026-12-01T09:01:00Z", "field": "rank", "value": 2
    }  # fmt: skip
    assert "Synthetic SRS" not in str(result.data["spec_items"])
    assert "Synthetic BRQ" not in str(result.data)
    loaded = model.load(result.data)
    assert loaded.spec_items[501].uid == UID_SRS
    assert loaded.spec_items[900].history.changes[1].value == 2


def test_caller_work_item_keeps_its_fields_and_gains_history(store):  # noqa: F811
    land_ado(store, ids=(11,))
    result = norm(store, work_items=items(11))
    (task,) = result.data["work_items"]
    assert task["title"] == "Synthetic task 11" and task["tier"] == "open"
    assert task["history"]["changes"][-1]["value"] == 1


def test_unconfigured_type_is_reported(store):  # noqa: F811
    land_ado(store, ids=(900,))
    result = norm(store, spec_types=("Requirement",))
    assert "spec_items" not in result.data
    assert any("type 'Feature'" in p for p in result.problems)


def test_merged_event_carries_the_commit(store):  # noqa: F811
    land(store, [change(201, "wi-11", day=10, footers=("TFS: #11",))])
    result = norm(store, work_items=items(11))
    (merged,) = [
        e for e in result.data["topics"][0]["changes"][0]["events"] if e["kind"] == "merged"
    ]
    assert merged["commit"] == "020101".ljust(40, "0")
    assert model.load(result.data).topics["topic-201"].changes[0].events[-1].commit


def test_revert_names_the_change_it_undoes(store):  # noqa: F811
    land(
        store,
        [change(201, None, day=10, footers=("TFS: #13",)), revert_of(202, "020101".ljust(40, "0"))],
    )
    result = norm(store, work_items=items(13))
    by_id = {t["id"]: t for t in result.data["topics"]}
    assert by_id["topic-202"]["changes"][0]["reverts"] == 201
    assert "reverts" not in by_id["topic-201"]["changes"][0]
    assert model.load(result.data).topics["topic-202"].changes[0].reverts == 201


def test_revert_of_an_unknown_commit_is_reported(store):  # noqa: F811
    land(store, [revert_of(202, "f" * 40)])
    result = norm(store, work_items=items(13))
    assert "reverts" not in result.data["topics"][0]["changes"][0]
    assert any("no landed change merged" in p for p in result.problems)


def spans_of(data, wi_id):
    loaded = model.load(data)
    result = next(r for r in compute(loaded) if r.item.id == wi_id)
    return result.spans, result.critical_topic, result.activity, result.cycle_time


def test_spec_change_naming_srs_and_task_leaves_task_spans_unchanged(store):  # noqa: F811
    land_ado(store, ids=(501,))
    code = change(201, "wi-11", day=10, footers=("TFS: #11",))
    land(store, [code])
    before = norm(store, work_items=items(11), spec_repos=[SPEC_REPO])
    land(store, [spec_change(301, "TFS: #501, #11", day=12)])
    after = norm(store, work_items=items(11), spec_repos=[SPEC_REPO])
    spec = next(t for t in after.data["topics"] if t["id"] == "topic-301")
    assert spec["role"] == "spec"
    assert spec["srs"] == [{"id": 501}]
    assert spec["wi_ids"] == [11]
    assert spans_of(after.data, 11) == spans_of(before.data, 11)
    # Without spec_repos the same change is an ordinary code topic of the Task.
    plain = norm(store, work_items=items(11))
    assert "role" not in next(t for t in plain.data["topics"] if t["id"] == "topic-301")


def test_spec_topic_does_not_make_a_task_implementation(store):  # noqa: F811
    land(store, [spec_change(301, "TFS: #11")])
    result = norm(store, work_items=items(11), spec_repos=[SPEC_REPO])
    assert spans_of(result.data, 11)[2] == "unclassified"


def test_spec_change_with_only_spec_item_keeps_the_uid(store):  # noqa: F811
    land(store, [spec_change(301, f"Spec-Item: {UID_NEW}")])
    result = norm(store, spec_repos=[SPEC_REPO])
    (topic,) = result.data["topics"]
    assert topic["role"] == "spec" and topic["srs"] == [{"uid": UID_NEW}]
    assert topic["wi_ids"] == []
    assert model.load(result.data).topics["topic-301"].srs_uids == (UID_NEW,)


def test_topic_across_spec_and_code_repos_is_code_and_reported(store):  # noqa: F811
    land(store, [spec_change(301, "TFS: #11", topic="t"), change(302, "t", day=10)])
    result = norm(store, work_items=items(11), spec_repos=[SPEC_REPO])
    (topic,) = result.data["topics"]
    assert "role" not in topic
    assert any("spec and code repos" in p for p in result.problems)


# ------------------------------------------------------------------- the input format


def base():
    return {
        "schema": model.SCHEMA,
        "version": model.VERSION,
        "as_of": "2026-12-31T00:00:00Z",
        "work_items": [
            {
                "id": 11,
                "type": "Task",
                "team": "kernel",
                "title": "t",
                "states": [{"rev": 1, "state": "Proposed", "at": "2026-12-01T00:00:00Z"}],
            }
        ],
        "topics": [],
    }


def test_spec_item_with_a_title_is_refused():
    data = base()
    data["spec_items"] = [{"id": 501, "type": "Requirement", "title": "secret"}]
    with pytest.raises(model.InputError, match="no requirement text"):
        model.load(data)


@pytest.mark.parametrize(
    ("change_entry", "message"),
    [
        ({"rev": 2, "at": "2026-12-02T00:00:00Z", "field": "state"}, "field"),
        ({"rev": 2, "at": "2026-12-02T00:00:00Z", "field": "rank", "value": "1"}, "rank"),
        ({"rev": 2, "at": "2026-12-02T00:00:00Z", "field": "link", "action": "x"}, "action"),
        ({"rev": 2, "at": "2026-12-02", "field": "iteration"}, "zone"),
        ({"rev": 2, "at": "2026-12-02T00:00:00Z", "field": "tags", "added": [1]}, "tags"),
    ],
)
def test_bad_history_entries_are_refused(change_entry, message):
    data = base()
    data["work_items"][0]["history"] = {"changes": [change_entry]}
    with pytest.raises(model.InputError, match=message):
        model.load(data)


def test_commit_only_on_merged_and_srs_only_on_spec_topics():
    topic = {
        "id": "t",
        "wi_ids": [11],
        "changes": [
            {
                "number": 1,
                "events": [{"at": "2026-12-02T00:00:00Z", "kind": "ready", "commit": "abcdef0"}],
            }
        ],
    }
    data = base()
    data["topics"] = [topic]
    with pytest.raises(model.InputError, match="commit"):
        model.load(data)
    data = base()
    data["topics"] = [{"id": "t", "wi_ids": [11], "srs": [{"id": 501}]}]
    with pytest.raises(model.InputError, match="only a spec topic"):
        model.load(data)
    data["topics"][0]["role"] = "spec"
    data["topics"][0]["srs"] = [{"id": 501, "uid": UID_NEW}]
    with pytest.raises(model.InputError, match="exactly one"):
        model.load(data)


def test_spec_topic_is_out_of_the_task_cycle_in_a_hand_written_input():
    data = base()
    data["work_items"][0]["states"] += [
        {"rev": 2, "state": "Active", "at": "2026-12-02T00:00:00Z"},
        {"rev": 3, "state": "Closed", "at": "2026-12-09T00:00:00Z"},
    ]
    spec = {
        "id": "spec",
        "role": "spec",
        "wi_ids": [11],
        "srs": [{"id": 501}],
        "changes": [
            {
                "number": 9,
                "events": [
                    {"at": "2026-12-03T00:00:00Z", "kind": "patchset", "patchset": 1},
                    {"at": "2026-12-08T00:00:00Z", "kind": "merged", "commit": "abcdef0"},
                ],
            }
        ],
    }
    with_spec = copy.deepcopy(data)
    with_spec["topics"] = [spec]
    assert spans_of(with_spec, 11) == spans_of(data, 11)
    assert model.load(with_spec).topics_of(11) == []


def test_equal_spec_items_merge_and_a_work_item_id_cannot_be_a_spec_item():
    data = base()
    data["spec_items"] = [{"id": 501, "type": "Requirement"}]
    other = base()
    other["work_items"][0]["id"] = 12
    other["spec_items"] = [{"id": 501, "type": "Requirement"}]
    assert set(model.merge([model.load(data), model.load(other)]).spec_items) == {501}
    other["spec_items"] = [{"id": 501, "type": "Feature"}]
    with pytest.raises(model.InputError, match="differs"):
        model.merge([model.load(data), model.load(other)])
    other["spec_items"] = [{"id": 11, "type": "Feature"}]
    with pytest.raises(model.InputError, match="work items in one input"):
        model.merge([model.load(data), model.load(other)])


def test_change_abandoned_before_queue_time_and_restored_later_is_not_expected_tested(store):  # noqa: F811
    from test_normalize import AUTHOR, build_run, ci_comment, gt

    comments = [
        ci_comment("c10", gt(3, "11:05:00"), "Patch Set 1: Verified+1"),
        ci_comment("c11", gt(4, "11:05:00"), "Patch Set 1: Verified+1"),
    ]
    abandon = msg("a1", gt(3, "10:00:00"), "Abandoned", AUTHOR, 1, gerrit.TAG_ABANDON)
    restore = msg("r1", gt(4, "09:00:00"), "Restored", AUTHOR, 1, gerrit.TAG_RESTORE)
    land(
        store,
        [
            change(901, "multi", day=3, merged=False, messages=comments),
            change(902, "multi", day=3, merged=False, messages=[abandon, restore]),
        ],
        [
            build_run(7100, "multi", day=3, queued="10:30:00", finished="11:00:00"),
            build_run(7101, "multi", day=4, queued="10:30:00", finished="11:00:00"),
        ],
    )
    result = norm(store, work_items=items(11))
    (topic,) = result.data["topics"]
    before, after = topic["builds"]
    # 902 was abandoned when 7100 was queued: 901 alone is the whole tested set.
    assert before["tested"] == {"901": 1}
    assert not any("build 7100" in p for p in result.problems)
    # Queued after the restore, 7101 had to test 902 too.
    assert "tested" not in after
    assert any("build 7101: no CI comment names changes 902" in p for p in result.problems)


def test_bad_dates_and_rank_text_are_reported_or_read(store):  # noqa: F811
    from test_ado_ingest import ch, first, upd

    updates = {
        11: [
            first("Task", "x"),
            upd(2, 2, Microsoft__VSTS__Common__BusinessValue=ch(None, "2e0")),
            upd(3, 3, Microsoft__VSTS__Common__BusinessValue=ch(None, "nan")),
        ]
    }
    updates[11][0].fields["System.CreatedDate"] = ch(None, "yesterday")
    updates[11][2].fields["System.ChangedDate"] = ch(None, "not a date")
    ado.land(store, FakeAdo(updates), ids=[11], fields=FIELDS)
    result = norm(store)
    (task,) = result.data["work_items"]
    assert "created_at" not in task["history"]
    assert task["history"]["changes"][-1] == {
        "rev": 2, "at": "2026-12-02T09:02:00Z", "field": "rank", "value": 2
    }  # fmt: skip
    assert any("creation date 'yesterday'" in p for p in result.problems)
    assert any("rank 'nan' is not a number" in p for p in result.problems)
    assert any("rev 3: the revision has no readable date" in p for p in result.problems)


def test_change_abandoned_at_the_queue_instant_still_counts_as_open(store):  # noqa: F811
    from test_normalize import AUTHOR, build_run, ci_comment, gt

    comment = ci_comment("c10", gt(3, "11:05:00"), "Patch Set 1: Verified+1")
    abandon = msg("a1", gt(3, "10:30:00"), "Abandoned", AUTHOR, 1, gerrit.TAG_ABANDON)
    land(
        store,
        [
            change(901, "multi", day=3, merged=False, messages=[comment]),
            change(902, "multi", day=3, merged=False, messages=[abandon]),
        ],
        [build_run(7100, "multi", day=3, queued="10:30:00", finished="11:00:00")],
    )
    result = norm(store, work_items=items(11))
    assert "tested" not in result.data["topics"][0]["builds"][0]
    assert any("build 7100: no CI comment names changes 902" in p for p in result.problems)
