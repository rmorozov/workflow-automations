"""Normalizer: landed Gerrit changes and pipeline runs become one linked, pseudonymous input."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from workflow_automations.ado_common.updates import FieldChange, History
from workflow_automations.cycle_time import model
from workflow_automations.cycle_time import normalize as normalize_module
from workflow_automations.cycle_time.ingest import gerrit, logs, pipelines
from workflow_automations.cycle_time.ingest.pipelines import DefinitionMap
from workflow_automations.cycle_time.normalize import (
    NormalizeError,
    Pseudonyms,
    WorkItemInput,
    dumps,
    normalize,
    states_from_history,
)
from workflow_automations.cycle_time.spans import compute
from workflow_automations.cycle_time.store import LandingStore

SALT = b"synthetic-salt-0123456789"
AUTHOR, REVIEWER, CI_BOT = 1000001, 1000002, 1000099
# Names, accounts and emails that are in the landed payloads and must not leave them.
SECRETS = (
    "Alice Example",
    "alice@example.com",
    "Bob Reviewer",
    "bob@example.com",
    "ci-robot",
    str(AUTHOR),
    str(REVIEWER),
    str(CI_BOT),
)
KINDS = DefinitionMap.from_mapping({"10": "review", "12": "nightly"})
AS_OF = "2026-12-31T00:00:00Z"


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 29, tzinfo=UTC)

    def __call__(self):
        self.now += timedelta(seconds=1)
        return self.now


def gt(day, clock):
    """A Gerrit timestamp (UTC, no zone) on a December 2026 day."""
    return f"2026-12-{day:02d} {clock}.000000000"


def account(n):
    names = {AUTHOR: "Alice Example", REVIEWER: "Bob Reviewer", CI_BOT: "ci-robot"}
    return {
        "_account_id": n,
        "name": names[n],
        "email": f"{names[n].split()[0].lower()}@example.com",
    }


def msg(n, when, text, author, ps, tag=None):
    message = {"id": f"m{n}", "author": account(author), "date": when, "message": text}
    message["_revision_number"] = ps
    if tag:
        message["tag"] = tag
    return message


def change(number, topic, *, day, footers=("",), merged=True, messages=(), created=None):
    """A change with one patchset per footer block, reviewed +2 and merged on ``day``."""
    created = created or gt(day, "09:00:00")
    revisions = {}
    events = []
    for i, footer in enumerate(footers, start=1):
        revisions[f"{number:04d}{i:02d}".ljust(40, "0")] = {
            "_number": i,
            "created": gt(day, f"{8 + i:02d}:00:00"),
            "uploader": account(AUTHOR),
            "kind": "REWORK",
            "commit": {
                "subject": "Fix",
                "message": f"Fix\n\nLonger text.\n\n{footer}\nChange-Id: I{number}\n",
                "author": {"name": "Alice Example", "email": "alice@example.com"},
                "committer": {"name": "Alice Example", "email": "alice@example.com"},
            },
        }
        events.append(
            msg(
                f"{number}u{i}",
                gt(day, f"{8 + i:02d}:00:00"),
                f"Uploaded patch set {i}.",
                AUTHOR,
                i,
                gerrit.TAG_UPLOAD,
            )
        )
    last = len(footers)
    events += list(messages)
    data = {
        "project": "platform/kernel",
        "branch": "main",
        "_number": number,
        "change_id": f"I{number}",
        "status": "MERGED" if merged else "NEW",
        "created": created,
        "updated": gt(day, "18:00:00"),
        "owner": account(AUTHOR),
        "current_revision": f"{number:04d}{last:02d}".ljust(40, "0"),
        "revisions": revisions,
        "labels": {},
    }
    if topic:
        data["topic"] = topic
    if merged:
        data["submitted"] = gt(day, "17:00:00")
        events += [
            msg(
                f"{number}r",
                gt(day, "16:00:00"),
                f"Patch Set {last}: Code-Review+2",
                REVIEWER,
                last,
            ),
            msg(
                f"{number}m",
                gt(day, "17:00:00"),
                "Change has been successfully merged",
                REVIEWER,
                last,
                gerrit.TAG_MERGED,
            ),
        ]
    data["messages"] = sorted(events, key=lambda m: m["date"])
    return data


def build_run(build_id, topic, *, day, queued, finished, result="succeeded", definition=10):
    return {
        "id": build_id,
        "buildNumber": f"26.0.{build_id}",
        "definition": {"id": definition, "name": "review"},
        "status": "completed",
        "result": result,
        "queueTime": f"2026-12-{day:02d}T{queued}Z",
        "startTime": f"2026-12-{day:02d}T{queued}Z",
        "finishTime": f"2026-12-{day:02d}T{finished}Z",
        "templateParameters": {"topic": topic},
        "requestedFor": {"displayName": "Alice Example", "uniqueName": "alice@example.com"},
    }


class Model:
    def __init__(self, data):
        self.data = data

    def serialize(self, keep_readonly=False):
        return dict(self.data)


class Page:
    def __init__(self, value):
        self.value = value
        self.continuation_token = None


class FakeBuildClient:
    def __init__(self, runs):
        self.runs = runs

    def get_builds(self, project, **kwargs):
        return Page([Model(r) for r in self.runs])


def land(store, changes=(), runs=()):
    with store.run(gerrit.SOURCE, meta={"gerrit_version": "3.9.1"}) as run:
        for data in changes:
            run.put_json(gerrit.KIND_CHANGE, data["_number"], data)
    if runs:
        pipelines.land_runs(
            store, FakeBuildClient(runs), "Platform", min_time=datetime(2026, 11, 1, tzinfo=UTC)
        )


@pytest.fixture
def store(tmp_path):
    with LandingStore.create(tmp_path / "landing.sqlite", clock=Clock()) as landing:
        yield landing


def items(*ids):
    return [
        WorkItemInput(
            id=i,
            type="Task",
            team="kernel",
            title=f"Synthetic task {i}",
            states=(
                (1, "Proposed", "2026-11-30T08:00:00Z"),
                (2, "Active", "2026-12-01T08:00:00Z"),
                (3, "Closed", "2026-12-28T18:00:00Z"),
            ),
            tier="open",
        )
        for i in ids
    ]


def run(store, wi_ids=(11, 12, 13, 14), **options):
    return normalize(
        store,
        as_of=AS_OF,
        work_items=items(*wi_ids),
        pseudonyms=Pseudonyms(SALT),
        definitions=KINDS,
        **options,
    )


def topics_by_name(result):
    return {t.get("name", t["id"]): t for t in result.data["topics"]}


def ci_comment(n, when, text, ps=1):
    return msg(n, when, text, CI_BOT, ps, "autogenerated:ci")


def full_fixture():
    """Every case of the acceptance evidence in one store."""
    return [
        # Multi-ID footer, plus a CI comment with a build-run-id line and one without.
        change(
            201,
            "login",
            day=2,
            footers=("TFS: #11, #12",),
            messages=[
                ci_comment(
                    "c1", gt(2, "11:05:00"), "Patch Set 1: Verified+1\n\nbuild-run-id: 7001"
                ),
                ci_comment("c2", gt(2, "13:04:00"), "Patch Set 1: Verified+1\n\nBuild passed"),
            ],
        ),
        # A renamed topic: 301 was wi-14, then renamed; 302 still carries wi-14.
        change(
            301,
            "feature-y",
            day=5,
            messages=[
                msg("t1", gt(5, "09:30:00"), "Topic set to wi-14", AUTHOR, 1),
                msg("t2", gt(5, "10:30:00"), "Topic changed from wi-14 to feature-y", AUTHOR, 1),
            ],
        ),
        change(302, "wi-14", day=5, footers=("",)),
        # A reused topic string: two unrelated topics three weeks apart.
        change(401, "fix", day=1, footers=("TFS: #13",)),
        change(402, "fix", day=22, footers=("TFS: #11",)),
    ]


def full_runs():
    return [
        build_run(7001, "login", day=2, queued="10:30:00", finished="11:00:00"),
        build_run(7002, "login", day=2, queued="12:30:00", finished="13:00:00"),
        build_run(7003, "fix", day=22, queued="10:30:00", finished="11:00:00", result="failed"),
        build_run(7004, None, day=2, queued="00:00:00", finished="01:00:00", definition=12),
    ]


def test_multi_id_footer_links_every_id_with_high_confidence(store):
    land(store, full_fixture(), full_runs())
    login = topics_by_name(run(store))["login"]
    assert login["wi_ids"] == [11, 12]
    assert login["links"] == [
        {"wi_id": 11, "link_source": "footer", "confidence": "high"},
        {"wi_id": 12, "link_source": "footer", "confidence": "high"},
    ]


def test_a_change_keeps_its_change_id_to_pair_cherry_picks(store):
    land(store, full_fixture(), full_runs())
    data = run(store).data
    found = {c["number"]: c["change_id"] for t in data["topics"] for c in t["changes"]}
    assert found and all(name == f"I{number}" for number, name in found.items())
    parsed = model.load(data)
    assert {c.change_id for t in parsed.topics.values() for c in t.changes} == set(found.values())


def test_renamed_topic_stays_one_topic_and_keeps_the_old_name_link(store):
    land(store, full_fixture(), full_runs())
    result = run(store)
    renamed = [t for t in result.data["topics"] if t["id"] == "topic-301"]
    assert len(renamed) == 1
    topic = renamed[0]
    assert [c["number"] for c in topic["changes"]] == [301, 302]
    # The name is the newest change's topic (302, on a tie by number); the other is an alias.
    assert (topic["name"], topic["aliases"]) == ("wi-14", ["feature-y"])
    assert topic["links"] == [{"wi_id": 14, "link_source": "topic_name", "confidence": "medium"}]
    assert not any(t["id"] == "topic-302" for t in result.data["topics"])


def test_topic_renamed_on_every_change_links_by_its_old_name(store):
    renamed = change(
        303,
        "feature-z",
        day=6,
        messages=[msg("t3", gt(6, "10:30:00"), "Topic changed from wi-13 to feature-z", AUTHOR, 1)],
    )
    land(store, [renamed])
    topic = topics_by_name(run(store))["feature-z"]
    assert topic["aliases"] == ["wi-13"]
    assert topic["wi_ids"] == [13]


def test_reused_topic_string_is_two_topics(store):
    land(store, full_fixture(), full_runs())
    fix = [t for t in run(store).data["topics"] if t.get("name") == "fix"]
    assert [(t["id"], t["wi_ids"]) for t in fix] == [("topic-401", [13]), ("topic-402", [11])]
    # The build of the later topic goes to the later topic only.
    assert [b["id"] for b in fix[0]["builds"]] == []
    assert [b["id"] for b in fix[1]["builds"]] == [7003]
    assert fix[1]["builds"][0]["result"] == "fail"


def test_reuse_gap_decides_contiguity(store):
    land(store, full_fixture(), full_runs())
    fix = [
        t for t in run(store, reuse_gap=timedelta(days=30)).data["topics"] if t.get("name") == "fix"
    ]
    assert [t["id"] for t in fix] == ["topic-401"]
    assert [c["number"] for c in fix[0]["changes"]] == [401, 402]


def test_ci_comments_join_builds_by_footer_or_by_time(store):
    land(store, full_fixture(), full_runs())
    result = run(store)
    builds = {b["id"]: b for b in topics_by_name(result)["login"]["builds"]}
    assert builds[7001]["tested"] == {"201": 1}
    assert builds[7001]["tested_links"] == [
        {"change": 201, "link_source": "footer", "confidence": "high"}
    ]
    assert builds[7002]["tested"] == {"201": 1}
    assert builds[7002]["tested_links"] == [
        {"change": 201, "link_source": "time", "confidence": "low"}
    ]
    # The nightly is not a gate build and goes nowhere.
    assert 7004 not in {b["id"] for t in result.data["topics"] for b in t["builds"]}


def test_a_named_build_gets_the_labels_its_comments_voted_on(store):
    named = "\n\nbuild-run-id: 7001"
    data = change(
        201,
        "login",
        day=2,
        messages=[
            ci_comment("c0", gt(2, "10:35:00"), "Build started" + named),
            ci_comment("c1", gt(2, "11:01:00"), "Patch Set 1: Verified+1 Code-Review+1" + named),
            ci_comment("c2", gt(2, "11:02:00"), "Patch Set 1: Lint-1" + named),
            ci_comment("c3", gt(2, "13:04:00"), "Patch Set 1: Style+1"),
        ],
    )
    runs = [
        build_run(7001, "login", day=2, queued="10:30:00", finished="11:00:00"),
        build_run(7002, "login", day=2, queued="12:30:00", finished="13:00:00"),
    ]
    land(store, [data], runs)
    result = run(store)
    builds = {b["id"]: b for b in topics_by_name(result)["login"]["builds"]}
    assert builds[7001]["labels"] == ["Lint", "Verified"]
    # A join by time is a guess, so the build keeps unknown labels.
    assert "labels" not in builds[7002] and "tested" in builds[7002]
    loaded = {b.id: b.labels for t in model.load(result.data).topics.values() for b in t.builds}
    assert loaded == {7001: frozenset({"Lint", "Verified"}), 7002: None}


@pytest.mark.parametrize("result, known", [("succeeded", True), ("failed", False)])
def test_only_a_passed_build_has_known_labels_over_all_its_changes(store, result, known):
    named = "\n\nbuild-run-id: 7001"
    changes = [
        change(n, "login", day=2, messages=[ci_comment(f"m{n}", gt(2, "11:01:00"), text + named)])
        for n, text in ((201, "Patch Set 1: Build+1"), (202, "Patch Set 1: Lint+1"))
    ]
    run_7001 = build_run(7001, "login", day=2, queued="10:30:00", finished="11:00:00")
    run_7001["result"] = result
    land(store, changes, [run_7001])
    (build,) = topics_by_name(run(store))["login"]["builds"]
    assert build.get("labels") == (["Build", "Lint"] if known else None)


@pytest.mark.parametrize("vote, known", [("Lint+1", False), ("Report uploaded", True)])
@pytest.mark.parametrize("unnamed_first", [False, True])
def test_a_vote_joined_by_time_makes_a_named_builds_labels_unknown(
    store, vote, known, unnamed_first
):
    times = ("11:02:00", "11:01:00") if unnamed_first else ("11:01:00", "11:02:00")
    comments = [
        ci_comment("a", gt(2, times[0]), "Patch Set 1: Build+1\n\nbuild-run-id: 7001"),
        ci_comment("b", gt(2, times[1]), f"Patch Set 1: {vote}"),
    ]
    comments.sort(key=lambda m: m["date"])
    build = build_run(7001, "login", day=2, queued="10:30:00", finished="11:00:00")
    land(store, [change(201, "login", day=2, messages=comments)], [build])
    (built,) = topics_by_name(run(store))["login"]["builds"]
    assert built.get("labels") == (["Build"] if known else None)
    assert built["tested_links"][0]["link_source"] == "footer"


def test_a_rerun_that_fails_before_all_its_votes_is_still_a_retry(store):
    comments = [
        ci_comment("a", gt(2, "11:00:00"), "Patch Set 1: Build+1 Test-1\n\nbuild-run-id: 7001"),
        ci_comment("b", gt(2, "11:30:00"), "Patch Set 1: Build-1\n\nbuild-run-id: 7002"),
    ]
    runs = [
        build_run(7001, "login", day=2, queued="10:30:00", finished="11:00:00"),
        build_run(7002, "login", day=2, queued="11:10:00", finished="11:30:00"),
    ]
    for r in runs:
        r["result"] = "failed"
    data = change(201, "login", day=2, footers=("TFS: #11",), merged=False, messages=comments)
    land(store, [data], runs)
    out = run(store, wi_ids=(11,)).data | {"labels": {"mandatory": ["Build", "Test"]}}
    (result,) = compute(model.load(out))
    at = model.parse_time("2026-12-02T11:00:00Z", "")
    assert [s.kind for s in result.spans if s.start == at] == ["ci_retry"]


def test_ci_comment_outside_the_window_is_reported_not_joined(store):
    data = change(
        201,
        "login",
        day=2,
        footers=("TFS: #11",),
        messages=[ci_comment("c2", gt(2, "13:30:00"), "Patch Set 1: Verified+1")],
    )
    land(store, [data], [build_run(7002, "login", day=2, queued="12:30:00", finished="13:00:00")])
    result = run(store)
    assert "tested" not in topics_by_name(result)["login"]["builds"][0]
    assert any("no build-run-id and no build finished just before" in p for p in result.problems)
    joined = run(store, join_window=timedelta(minutes=45))
    assert topics_by_name(joined)["login"]["builds"][0]["tested"] == {"201": 1}


def test_build_run_id_of_an_unknown_build_is_reported(store):
    data = change(
        201,
        "login",
        day=2,
        messages=[ci_comment("c1", gt(2, "11:05:00"), "Verified+1\nbuild-run-id: 9999")],
    )
    land(store, [data])
    result = run(store)
    assert any("build 9999 is not a gate build of the topic" in p for p in result.problems)


def test_ci_accounts_mark_untagged_comments_as_ci(store):
    untagged = msg("c3", gt(2, "11:05:00"), "Patch Set 1: Verified+1", CI_BOT, 1)
    land(
        store,
        [change(201, "login", day=2, messages=[untagged])],
        [build_run(7001, "login", day=2, queued="10:30:00", finished="11:00:00")],
    )
    assert "tested" not in topics_by_name(run(store))["login"]["builds"][0]
    tested = run(store, ci_accounts=[CI_BOT])
    assert topics_by_name(tested)["login"]["builds"][0]["tested"] == {"201": 1}


def test_no_name_or_account_reaches_the_output(store):
    land(store, full_fixture(), full_runs())
    text = dumps(run(store).data)
    for secret in SECRETS:
        assert secret not in text
    assert "Longer text" not in text  # commit messages stay in the store
    reviewers = {
        e["reviewer"]
        for t in json.loads(text)["topics"]
        for c in t["changes"]
        for e in c["events"]
        if "reviewer" in e
    }
    assert reviewers == {Pseudonyms(SALT).gerrit(REVIEWER), Pseudonyms(SALT).gerrit(CI_BOT)}


def test_output_is_deterministic_and_salt_dependent(store):
    land(store, full_fixture(), full_runs())
    first = dumps(run(store).data)
    assert dumps(run(store).data) == first
    other = normalize(
        store,
        as_of=AS_OF,
        work_items=items(11, 12, 13, 14),
        pseudonyms=Pseudonyms(b"another-salt-0123456789"),
        definitions=KINDS,
    )
    assert dumps(other.data) != first
    assert Pseudonyms(SALT).gerrit(REVIEWER) not in dumps(other.data)


def test_output_loads_as_input_and_gives_spans(store):
    land(store, full_fixture(), full_runs())
    data = run(store).data
    loaded = model.load(data)
    assert set(loaded.topics) == {"topic-201", "topic-301", "topic-401", "topic-402"}
    assert loaded.topics["topic-201"].builds[0].tested == {201: 1}
    results = compute(loaded)
    assert {r.item.id for r in results} == {11, 12, 13, 14}


def test_footer_dropped_in_a_later_patchset_is_not_a_link(store):
    land(store, [change(501, "cleanup", day=3, footers=("TFS: #11", "TFS: #12"))])
    result = run(store)
    assert topics_by_name(result)["cleanup"]["wi_ids"] == [12]
    assert any("TFS #11 was in an earlier patchset's footer only" in p for p in result.problems)


def test_footer_and_topic_name_agree(store):
    land(store, [change(601, "wi-11-login", day=3, footers=("TFS: #11",))])
    links = topics_by_name(run(store))["wi-11-login"]["links"]
    assert links == [{"wi_id": 11, "link_source": "footer+topic_name", "confidence": "high"}]


def test_malformed_footer_is_reported(store):
    land(store, [change(602, "x", day=3, footers=("TFS: 11",))])
    result = run(store)
    assert topics_by_name(result)["x"]["wi_ids"] == []
    assert any(p.startswith("change 602 patchset 1: TFS footer") for p in result.problems)


def test_change_without_topic_is_its_own_topic(store):
    land(store, [change(701, None, day=3, footers=("TFS: #13",))])
    (topic,) = run(store).data["topics"]
    assert topic["id"] == "topic-701"
    assert "name" not in topic
    assert topic["wi_ids"] == [13]


def test_gate_build_without_matching_topic_is_reported(store):
    land(
        store,
        [change(201, "login", day=2)],
        [build_run(7009, "elsewhere", day=2, queued="10:30:00", finished="11:00:00")],
    )
    result = run(store)
    assert any("build 7009: topic 'elsewhere' matches no change" in p for p in result.problems)


def test_as_of_hides_later_landing(store):
    land(store, [change(201, "login", day=2)])
    result = normalize(
        store,
        as_of="2026-12-01T00:00:00Z",
        work_items=[],
        pseudonyms=Pseudonyms(SALT),
        definitions=KINDS,
    )
    # The landing clock starts on 2026-12-29, so nothing was observed by then.
    assert result.data["topics"] == []
    assert result.data["as_of"] == "2026-12-01T00:00:00Z"


def test_weak_salt_and_bad_options_are_refused(store):
    with pytest.raises(NormalizeError, match="at least 16 bytes"):
        Pseudonyms(b"short")
    with pytest.raises(NormalizeError, match="at least 16 bytes"):
        Pseudonyms("a text salt is not bytes")  # type: ignore[arg-type]
    assert "synthetic" not in repr(Pseudonyms(SALT))
    with pytest.raises(NormalizeError, match="no time zone"):
        normalize(
            store,
            as_of="2026-12-31T00:00:00",
            work_items=[],
            pseudonyms=Pseudonyms(SALT),
            definitions=KINDS,
        )
    with pytest.raises(NormalizeError, match="given twice"):
        normalize(
            store,
            as_of=AS_OF,
            work_items=items(11) + items(11),
            pseudonyms=Pseudonyms(SALT),
            definitions=KINDS,
        )
    with pytest.raises(NormalizeError, match="must not be negative"):
        run(store, reuse_gap=timedelta(days=-1))


def test_states_from_history_keeps_cycle_states_only():
    history = History(
        fields=[
            FieldChange(5, 1, "2026-12-01T08:00:00Z", "System.State", None, "Proposed"),
            FieldChange(5, 2, "2026-12-01T09:00:00Z", "System.Title", "a", "b"),
            FieldChange(5, 3, "2026-12-02T09:00:00Z", "System.State", "Proposed", "Active"),
            FieldChange(5, 4, "2026-12-03T09:00:00Z", "System.State", "Active", "Removed"),
            FieldChange(5, 5, None, "System.State", "Removed", "Closed"),
        ]
    )
    states, problems = states_from_history(history)
    assert states == {
        5: [
            (1, "Proposed", "2026-12-01T08:00:00Z"),
            (3, "Active", "2026-12-02T09:00:00Z"),
            (4, "Proposed", "2026-12-03T09:00:00Z"),  # taken back later
        ]
    }
    assert problems == [
        "work item 5 rev 5: the revision has no date",
    ]


def test_states_from_history_leaves_out_a_removed_item():
    def state(wi_id, rev, value, date="2026-12-02T09:00:00Z"):
        return FieldChange(wi_id, rev, date, "System.State", None, value)

    states, problems = states_from_history(
        History(
            fields=[
                state(5, 2, "Removed", None),  # out of order and without a date
                state(5, 1, "Active"),
                state(6, 1, "On hold"),
                state(6, 2, "Active"),
            ]
        )
    )
    assert states == {6: [(2, "Active", "2026-12-02T09:00:00Z")]}
    assert "work item 5: it is Removed; left out" in problems
    assert "work item 6 rev 1: state 'On hold' is not a cycle-time state" in problems


def test_rename_away_from_a_reused_string_does_not_join_its_later_uses(store):
    renamed = change(
        801,
        "login",
        day=1,
        merged=False,
        messages=[msg("t8", gt(1, "09:10:00"), "Topic changed from fix to login", AUTHOR, 1)],
    )
    land(store, [renamed, change(802, "fix", day=2), change(803, "fix", day=25)])
    topics = {t["id"]: t for t in run(store).data["topics"]}
    assert sorted(topics) == ["topic-801", "topic-802", "topic-803"]
    assert (topics["topic-801"]["name"], topics["topic-801"]["aliases"]) == ("login", ["fix"])
    assert [t.get("name") for t in (topics["topic-802"], topics["topic-803"])] == ["fix", "fix"]


def test_rename_joins_the_old_string_only_while_held(store):
    # 811 held "fix" for its first hour, while 812 used it: one topic. 813 reuses "fix"
    # weeks later and stays apart, even though 811 is still open.
    renamed = change(
        811,
        "login",
        day=2,
        merged=False,
        messages=[msg("t9", gt(2, "10:00:00"), "Topic changed from fix to login", AUTHOR, 1)],
    )
    land(store, [renamed, change(812, "fix", day=2), change(813, "fix", day=25)])
    topics = {t["id"]: t for t in run(store).data["topics"]}
    assert sorted(topics) == ["topic-811", "topic-813"]
    assert [c["number"] for c in topics["topic-811"]["changes"]] == [811, 812]


def test_build_run_id_of_another_topics_build_is_not_joined(store):
    land(store, full_fixture(), full_runs())
    stray = change(
        201,
        "login",
        day=2,
        footers=("TFS: #11, #12",),
        messages=[ci_comment("c9", gt(22, "11:05:00"), "Verified-1\nbuild-run-id: 7003")],
    )
    land(store, [stray])
    result = run(store)
    fix = [t for t in result.data["topics"] if t["id"] == "topic-402"][0]
    assert "tested" not in fix["builds"][0]
    assert any("build 7003 belongs to topic-402, not topic-201" in p for p in result.problems)


def test_tested_is_left_out_when_a_live_change_has_no_ci_comment(store):
    comment = ci_comment("c10", gt(3, "11:05:00"), "Patch Set 1: Verified+1")
    land(
        store,
        [
            change(901, "multi", day=3, merged=False, messages=[comment]),
            change(902, "multi", day=3, merged=False),
        ],
        [build_run(7100, "multi", day=3, queued="10:30:00", finished="11:00:00")],
    )
    result = run(store)
    (build,) = topics_by_name(result)["multi"]["builds"]
    assert "tested" not in build
    assert build["tested_links"] == [{"change": 901, "link_source": "time", "confidence": "low"}]
    assert any("no CI comment names changes 902; tested left out" in p for p in result.problems)


def test_footer_from_an_older_patchset_is_reported(store):
    data = change(603, "y", day=3, footers=("TFS: #11", "TFS: #11"))
    for revision in data["revisions"].values():
        if revision["_number"] == 2:
            del revision["commit"]
    land(store, [data])
    result = run(store)
    assert topics_by_name(result)["y"]["wi_ids"] == [11]
    assert any(
        "patchset 2 has no commit message; footers read from patchset 1" in p
        for p in result.problems
    )


def test_unknown_tier_is_refused(store):
    item = WorkItemInput(11, "Task", "kernel", "t", ((1, "Active", AS_OF),), tier="secret")
    with pytest.raises(NormalizeError, match="tier must be one of"):
        normalize(
            store, as_of=AS_OF, work_items=[item], pseudonyms=Pseudonyms(SALT), definitions=KINDS
        )


def test_rename_that_would_merge_two_uses_of_a_string_is_reported(store):
    renamed = change(
        900,
        "login",
        day=1,
        merged=False,
        messages=[msg("t10", gt(25, "09:00:00"), "Topic changed from fix to login", AUTHOR, 1)],
    )
    land(store, [renamed, change(901, "fix", day=2), change(902, "fix", day=20, merged=False)])
    result = run(store)
    topics = {t["id"]: [c["number"] for c in t["changes"]] for t in result.data["topics"]}
    assert topics == {"topic-900": [900, 901], "topic-902": [902]}
    assert any(
        p.startswith("change 900 held 'fix' while topic-900 and topic-902")
        and p.endswith("not joined with topic-902")
        for p in result.problems
    )


def test_old_string_routes_builds_only_while_it_was_held(store):
    renamed = change(
        920,
        "login",
        day=1,
        merged=False,
        messages=[msg("t11", gt(1, "09:10:00"), "Topic changed from fix to login", AUTHOR, 1)],
    )
    land(
        store,
        [renamed, change(921, "fix", day=3)],
        [build_run(7600, "fix", day=3, queued="17:30:00", finished="18:00:00")],
    )
    topics = {t["id"]: [b["id"] for b in t["builds"]] for t in run(store).data["topics"]}
    assert topics == {"topic-920": [], "topic-921": [7600]}


def test_a_string_set_later_is_held_from_when_it_was_set(store):
    late = change(
        930,
        None,
        day=1,
        merged=False,
        messages=[
            msg("t12", gt(10, "10:00:00"), "Topic set to fix", AUTHOR, 1),
            msg("t13", gt(10, "11:00:00"), "Topic changed from fix to login", AUTHOR, 1),
        ],
    )
    late["topic"] = "login"
    land(store, [late, change(931, "fix", day=3)])
    topics = {t["id"]: [c["number"] for c in t["changes"]] for t in run(store).data["topics"]}
    assert topics == {"topic-930": [930], "topic-931": [931]}


# ---------------------------------------------------------- build times out of order


def _skewed(store, log_start, log_end, **times):
    """The builds and problems for one run whose log says ``log_start`` to ``log_end``."""
    data = build_run(7001, "login", day=2, queued="10:30:00", finished="11:00:00")
    data.update(times)
    land(store, [change(201, "login", day=2, footers=("TFS: #11",))], [data])
    rules = None
    if log_start:
        tool = {
            "name": "build",
            "glob": "*.log",
            "start": r"^(?P<ts>\S+) start",
            "finish": r"^(?P<ts>\S+) end",
        }
        rules = logs.LogRules.from_mapping(
            {"zone": "UTC", "dir_template": "{id}", "manifest_glob": "m.json", "tools": [tool]}
        )
        share = store.path.parent / "share"
        (share / "7001").mkdir(parents=True)
        text = f"2026-12-02T{log_start}Z start\n2026-12-02T{log_end}Z end\n"
        (share / "7001" / "a.log").write_text(text)
        logs.land_logs(store, share, rules, pipelines.read_runs(store, KINDS)[0])
    result = run(store, rules=rules)
    model.load(result.data)
    return result.data["topics"][0]["builds"], [p for p in result.problems if "build" in p]


def test_a_log_start_just_before_the_queue_time_is_the_queue_time(store):
    (build,), problems = _skewed(store, "10:29:58", "10:50:00")
    assert build["started_at"] == build["queued_at"] and build["ts_source"] == "log"
    assert build["finished_at"].startswith("2026-12-02T10:50:00")
    assert "build 7001: starts just before its queue time; the queue time is used" in problems


def test_log_times_far_out_of_order_give_way_to_the_pipelines(store):
    (build,), problems = _skewed(store, "08:30:00", "08:50:00")
    assert build["ts_source"] == "ado_pipeline"
    assert build["finished_at"].startswith("2026-12-02T11:00:00")
    assert "build 7001: log times are out of order; the pipeline's are used" in problems
    assert any("log times far outside the pipeline's: 1, first build 7001" in p for p in problems)


def test_a_build_out_of_order_in_the_pipeline_is_left_out(store):
    builds, problems = _skewed(store, None, None, finishTime="2026-12-02T09:00:00Z")
    assert builds == []
    assert "build 7001: queue, start and finish are out of order; left out" in problems


def test_far_log_times_with_a_skewed_pipeline_start_keep_the_build(store):
    (build,), _ = _skewed(store, "08:30:00", "08:50:00", startTime="2026-12-02T10:29:59Z")
    assert build["started_at"] == build["queued_at"] and build["ts_source"] == "ado_pipeline"


def test_a_vote_outside_the_input_range_is_left_out_and_named(store):
    vote = msg("p", gt(2, "10:00:00"), "Patch Set 1: Priority+3 Verified+1", REVIEWER, 1)
    land(store, [change(201, "login", day=2, messages=[vote])])
    result = run(store)
    model.load(result.data)
    votes = [e for e in result.data["topics"][0]["changes"][0]["events"] if e["kind"] == "vote"]
    assert {e["label"] for e in votes} == {"Verified", "Code-Review"}
    assert "change 201: votes outside -2..2 left out, label Priority" in result.problems


def test_a_build_is_placed_by_a_name_only_the_renamed_change_held(store, monkeypatch):
    rename = msg("t", gt(3, "12:00:00"), "Topic changed from fix to login", AUTHOR, 1)
    others = [change(310 + n, f"other-{n}", day=3) for n in range(5)]
    land(
        store,
        [change(301, "login", day=3, footers=("TFS: #11",), messages=[rename]), *others],
        [build_run(7301, "fix", day=3, queued="10:00:00", finished="10:30:00")],
    )
    asked = []
    carries = normalize_module._Topic.carries
    monkeypatch.setattr(
        normalize_module._Topic,
        "carries",
        lambda topic, name, at: asked.append(topic.name) or carries(topic, name, at),
    )
    result = run(store)
    assert [b["id"] for b in topics_by_name(result)["login"]["builds"]] == [7301]
    assert asked == ["login"]  # not every topic for every build
