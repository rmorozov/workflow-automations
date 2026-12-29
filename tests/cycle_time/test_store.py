"""Landing store: dedup by payload, append-only, atomic runs, deterministic reads."""

import io
import json
import sqlite3
import stat
import sys
from datetime import UTC, datetime, timedelta

import pytest

from workflow_automations.cycle_time import store
from workflow_automations.cycle_time.store import LandingError, LandingStore


class Clock:
    """A fake clock that moves one second per call."""

    def __init__(self):
        self.now = datetime(2026, 12, 1, 9, 0, tzinfo=UTC)

    def __call__(self):
        self.now += timedelta(seconds=1)
        return self.now


def new_store(tmp_path, name="landing.sqlite"):
    return LandingStore.create(tmp_path / name, clock=Clock())


def gerrit_body(status):
    # Gerrit prefixes JSON responses with )]}' to defeat XSSI; landing keeps it.
    return b")]}'\n" + json.dumps({"_number": 101, "status": status}).encode()


def ingest_fixture(landing):
    """Two ADO runs and one Gerrit run of synthetic data."""
    with landing.run("ado", params={"ids": [2, 1]}) as run:
        # Landed out of object order and out of time order: reads must sort.
        run.put_json(
            "updates",
            2,
            [{"rev": 1, "fields": {"System.State": "Proposed"}}],
            fetched_at="2026-12-01T08:59:30Z",
        )
        run.put_json(
            "updates",
            1,
            [{"rev": 1, "fields": {"System.State": "Active"}}],
            fetched_at="2026-12-01T08:59:20Z",
        )
    with landing.run("gerrit", meta={"gerrit_version": "3.9.1"}) as run:
        run.put("change", 101, gerrit_body("NEW"), store.JSON)
        run.put(
            "log",
            "build-7/compile.log",
            b"09:00:01 compile start\n09:04:10 compile end\n",
            "text/plain",
            meta={"file_sha256": "ab" * 32, "size": 4096},
        )
    with landing.run("ado", params={"ids": [1, 2]}) as run:
        run.put_json(
            "updates",
            1,
            [
                {"rev": 1, "fields": {"System.State": "Active"}},
                {"rev": 2, "fields": {"System.State": "Resolved"}},
            ],
        )
        run.put_json("updates", 2, [{"fields": {"System.State": "Proposed"}, "rev": 1}])


def toy_normalize(landing):
    """Stand-in for the CT-005 normalizer: a pure function of what the store returns."""
    out = {"ado": [], "gerrit": []}
    with landing.snapshot():
        for record in landing.latest("ado", "updates"):
            states = [rev["fields"]["System.State"] for rev in record.json()]
            out["ado"].append({"id": record.object_id, "seen": record.fetched_at, "states": states})
        for record in landing.latest("gerrit", "change"):
            out["gerrit"].append(record.json())
    # No sort_keys: the order of the lists is the store's read order.
    return json.dumps(out).encode()


def test_same_payload_twice_keeps_one_row_and_changed_payload_adds_one(tmp_path):
    with new_store(tmp_path) as landing:
        with landing.run("ado") as run:
            assert run.put_json("updates", 1, {"rev": 1, "state": "Active"}) is True
        with landing.run("ado") as run:
            # Same data, keys in another order: canonical JSON makes it the same payload.
            assert run.put_json("updates", 1, {"state": "Active", "rev": 1}) is False
        with landing.run("ado") as run:
            assert run.put_json("updates", 1, {"rev": 2, "state": "Resolved"}) is True
        db = landing._db
        assert db.execute("SELECT COUNT(*) FROM payload").fetchone() == (2,)
        assert db.execute("SELECT COUNT(*) FROM observation").fetchone() == (3,)
        history = landing.history("ado", "updates", 1)
        assert [r.json()["rev"] for r in history] == [1, 1, 2]
        assert [r.run_id for r in history] == [1, 2, 3]


def test_raw_bytes_are_kept_verbatim_and_deduplicated_by_bytes(tmp_path):
    with new_store(tmp_path) as landing:
        with landing.run("gerrit") as run:
            assert run.put("change", 101, gerrit_body("NEW"), store.JSON)
            assert not run.put("change", 101, gerrit_body("NEW"), store.JSON)
            assert run.put("change", 101, gerrit_body("MERGED"), store.JSON)
            # The same bytes for another object are that object's own payload.
            assert run.put("change", 102, gerrit_body("NEW"), store.JSON)
            # A new media type for the same bytes is a new payload, not an error.
            assert run.put("change", 101, gerrit_body("NEW"), "text/plain")
        bodies = [r.body for r in landing.history("gerrit", "change", "101")]
        assert bodies == [gerrit_body(s) for s in ("NEW", "NEW", "MERGED", "NEW")]
        assert landing.latest("gerrit", "change")[0].content_type == "text/plain"


def test_reverted_payload_is_the_latest_again(tmp_path):
    with new_store(tmp_path) as landing:
        for state in ("Active", "Resolved", "Active"):
            with landing.run("ado") as run:
                run.put_json("fields", 5, {"System.State": state})
        (latest,) = landing.latest("ado", "fields")
        assert latest.json() == {"System.State": "Active"}
        assert landing._db.execute("SELECT COUNT(*) FROM payload").fetchone() == (2,)


def test_latest_respects_as_of_and_reports_when_last_seen(tmp_path):
    with new_store(tmp_path) as landing:
        with landing.run("ado") as run:
            run.put_json("updates", 1, {"rev": 1}, fetched_at="2026-12-01T10:00:00+04:00")
        with landing.run("ado") as run:
            run.put_json("updates", 1, {"rev": 1}, fetched_at="2026-12-02T06:00:00Z")
        with landing.run("ado") as run:
            run.put_json("updates", 1, {"rev": 2}, fetched_at="2026-12-03T06:00:00Z")
        (latest,) = landing.latest("ado", "updates")
        assert latest.json() == {"rev": 2}
        (before,) = landing.latest("ado", "updates", as_of="2026-12-02T23:59:59Z")
        assert before.json() == {"rev": 1}
        # Seen unchanged on the second day, so an open cycle may run up to then.
        assert before.fetched_at == "2026-12-02T06:00:00.000000Z"
        assert landing.history("ado", "updates", 1)[0].fetched_at == "2026-12-01T06:00:00.000000Z"
        assert landing.latest("ado", "updates", as_of="2026-11-30T00:00:00Z") == []


def test_normalizer_output_is_byte_identical_across_two_runs(tmp_path):
    first = new_store(tmp_path, "a.sqlite")
    second = new_store(tmp_path, "b.sqlite")
    ingest_fixture(first)
    ingest_fixture(second)
    first.close()
    second.close()
    outputs, dumps = [], []
    for name in ("a.sqlite", "a.sqlite", "b.sqlite"):
        with LandingStore.open(tmp_path / name, readonly=True) as landing:
            outputs.append(toy_normalize(landing))
            buf = io.BytesIO()
            landing.dump(buf)
            dumps.append(buf.getvalue())
    assert outputs[0] == outputs[1] == outputs[2]
    assert dumps[0] == dumps[1] == dumps[2]
    normalized = json.loads(outputs[0])
    assert [item["id"] for item in normalized["ado"]] == ["1", "2"]
    assert normalized["ado"][0]["states"] == ["Active", "Resolved"]
    assert normalized["gerrit"] == [{"_number": 101, "status": "NEW"}]
    lines = [json.loads(line) for line in dumps[0].splitlines()]
    assert lines[0] == {"schema": store.SCHEMA, "version": store.VERSION}
    log = next(
        line["observation"] for line in lines if line.get("observation", {}).get("kind") == "log"
    )
    assert log["meta"] == {"file_sha256": "ab" * 32, "size": 4096}
    assert log["text"].startswith("09:00:01 compile start")


def test_dump_writes_non_utf8_bodies_as_hex(tmp_path):
    with new_store(tmp_path) as landing:
        with landing.run("logs") as run:
            run.put("excerpt", "x", b"\xff\x00")
        buf = io.BytesIO()
        landing.dump(buf)
        assert '"hex":"ff00"' in buf.getvalue().decode()


def test_failed_run_lands_nothing(tmp_path):
    with new_store(tmp_path) as landing:
        with pytest.raises(RuntimeError), landing.run("gerrit") as run:
            run.put("change", 101, gerrit_body("NEW"))
            raise RuntimeError("connection reset")
        assert landing.runs() == []
        assert landing.latest("gerrit", "change") == []
        with landing.run("gerrit") as run:
            assert run.put("change", 101, gerrit_body("NEW"))
        assert [r.id for r in landing.runs()] == [1]


def test_runs_keep_params_and_meta(tmp_path):
    with new_store(tmp_path) as landing:
        ingest_fixture(landing)
        runs = landing.runs("gerrit")
        assert [(r.source, r.meta) for r in runs] == [("gerrit", {"gerrit_version": "3.9.1"})]
        assert landing.runs("ado")[0].params == {"ids": [2, 1]}
        assert landing.runs()[0].started_at == "2026-12-01T09:00:01.000000Z"


def test_rows_cannot_be_updated_or_deleted(tmp_path):
    with new_store(tmp_path) as landing:
        ingest_fixture(landing)
    db = sqlite3.connect(tmp_path / "landing.sqlite")
    for sql in (
        "UPDATE payload SET body = x'00'",
        "DELETE FROM observation",
        "UPDATE run SET source = 'x'",
        "DELETE FROM store_meta",
    ):
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            db.execute(sql)
    db.close()


def test_create_refuses_an_existing_file_and_open_refuses_others(tmp_path):
    path = tmp_path / "landing.sqlite"
    LandingStore.create(path).close()
    with pytest.raises(FileExistsError):
        LandingStore.create(path)
    assert sorted(p.name for p in tmp_path.iterdir()) == ["landing.sqlite"]
    with pytest.raises(FileNotFoundError):
        LandingStore.open(tmp_path / "missing.sqlite")
    assert not (tmp_path / "missing.sqlite").exists()

    other = tmp_path / "other.sqlite"
    db = sqlite3.connect(other)
    db.execute("CREATE TABLE t (x)")
    db.close()
    with pytest.raises(LandingError, match="not a cycle-time landing store"):
        LandingStore.open(other)
    text = tmp_path / "notes.txt"
    text.write_text("hello")
    with pytest.raises(LandingError, match="not a cycle-time landing store"):
        LandingStore.open(text)

    future = tmp_path / "future.sqlite"
    LandingStore.create(future).close()
    db = sqlite3.connect(future)
    db.execute("DROP TRIGGER store_meta_no_update")
    db.execute("UPDATE store_meta SET value = '2' WHERE key = 'version'")
    db.commit()
    db.close()
    with pytest.raises(LandingError, match="version 2; this tool reads 1"):
        LandingStore.open(future)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permissions")
def test_new_store_is_private_to_its_owner(tmp_path):
    LandingStore.create(tmp_path / "landing.sqlite").close()
    assert stat.S_IMODE((tmp_path / "landing.sqlite").stat().st_mode) == 0o600


def test_readonly_store_refuses_a_run(tmp_path):
    new_store(tmp_path).close()
    with LandingStore.open(tmp_path / "landing.sqlite", readonly=True) as landing:
        with pytest.raises(LandingError, match="read-only"), landing.run("ado"):
            pass


@pytest.mark.parametrize(
    "call, message",
    [
        (lambda run: run.put("", 1, b"x"), "kind"),
        (lambda run: run.put("k", True, b"x"), "object_id"),
        (lambda run: run.put("k", " 1", b"x"), "object_id"),
        (lambda run: run.put("k", 1, "text"), "must be bytes"),
        (lambda run: run.put_json("k", 1, {"x": float("nan")}), "not JSON data"),
        (lambda run: run.put_json("k", 1, {"x": object()}), "not JSON data"),
        (lambda run: run.put("k", 1, b"x", meta={"t": datetime.now()}), "not JSON data"),
        (lambda run: run.put("k", 1, b"x", fetched_at="2026-12-01T09:00:00"), "no time zone"),
        (lambda run: run.put("k", 1, b"x", fetched_at=datetime(2026, 12, 1)), "no time zone"),
        (lambda run: run.put("k", 1, b"x", fetched_at="yesterday"), "not ISO 8601"),
        (lambda run: run.put("k", 1, b"x", fetched_at="0001-01-01T00:30:00+01:00"), "range"),
        (lambda run: run.put_json("k", 1, {"m": "\ud800"}), "not JSON data"),
    ],
)
def test_bad_values_are_refused(tmp_path, call, message):
    with new_store(tmp_path) as landing:
        with pytest.raises(LandingError, match=message), landing.run("ado") as run:
            call(run)
        assert landing.runs() == []


def test_runs_do_not_nest(tmp_path):
    with new_store(tmp_path) as landing:
        with landing.run("ado"):
            with pytest.raises(LandingError, match="already open"), landing.run("gerrit"):
                pass
        assert [r.source for r in landing.runs()] == ["ado"]


def test_utc_stamp_is_fixed_width_utc():
    assert store.utc_stamp("2026-12-01T13:00:00.5+04:00") == "2026-12-01T09:00:00.500000Z"
    assert store.utc_stamp(datetime(2026, 12, 1, 9, tzinfo=UTC)) == "2026-12-01T09:00:00.000000Z"


def test_a_run_handle_cannot_land_after_its_run_ended(tmp_path):
    with new_store(tmp_path) as landing:
        with landing.run("ado") as done:
            pass
        with pytest.raises(LandingError, match="has ended"):
            done.put_json("updates", 1, {"rev": 1})
        # A rolled-back run frees its id; its handle must not land under the next run.
        with pytest.raises(RuntimeError), landing.run("gerrit") as failed:
            raise RuntimeError("timeout")
        with landing.run("ado") as current:
            with pytest.raises(LandingError, match="has ended"):
                failed.put("change", 101, gerrit_body("NEW"))
            current.put_json("updates", 1, {"rev": 1})
        assert landing.latest("gerrit", "change") == []
        assert [(r.id, r.source) for r in landing.runs()] == [(1, "ado"), (2, "ado")]


def test_insert_or_replace_cannot_rewrite_a_row(tmp_path):
    with new_store(tmp_path) as landing:
        ingest_fixture(landing)
    db = sqlite3.connect(tmp_path / "landing.sqlite")
    db.execute("PRAGMA recursive_triggers = OFF")
    for sql in (
        "INSERT OR REPLACE INTO payload (id, source, kind, object_id, sha256, content_type,"
        " body, first_run) VALUES (1, 'ado', 'updates', '1', 'x', 'a/b', x'00', 1)",
        "INSERT OR REPLACE INTO payload (source, kind, object_id, sha256, content_type, body,"
        " first_run) SELECT source, kind, object_id, sha256, content_type, x'00', first_run"
        " FROM payload WHERE id = 1",
        "INSERT OR REPLACE INTO run (id, source, started_at, params, meta)"
        " VALUES (1, 'x', 'x', '{}', '{}')",
        "INSERT OR REPLACE INTO observation (id, run_id, payload_id, fetched_at, meta)"
        " VALUES (1, 1, 1, 'x', '{}')",
        "INSERT OR REPLACE INTO store_meta (key, value) VALUES ('version', '9')",
    ):
        with pytest.raises(sqlite3.DatabaseError, match="append-only"):
            db.execute(sql)
    db.close()


def test_content_type_parameters_do_not_split_a_payload(tmp_path):
    with new_store(tmp_path) as landing:
        with landing.run("ado") as run:
            assert run.put("updates", 1, b"{}", "application/json; charset=utf-8")
            assert not run.put("updates", 1, b"{}", "Application/JSON; api-version=7.1")
        (record,) = landing.latest("ado", "updates")
        assert record.content_type == "application/json"


def test_record_json_reads_gerrit_bodies_and_refuses_non_json(tmp_path):
    with new_store(tmp_path) as landing:
        with landing.run("gerrit") as run:
            run.put("change", 101, gerrit_body("NEW"), store.JSON)
            run.put("log", "x", b"not json", "text/plain")
        assert landing.latest("gerrit", "change")[0].json()["status"] == "NEW"
        assert landing.latest("gerrit", "change")[0].body.startswith(b")]}'")
        with pytest.raises(LandingError, match="not JSON"):
            landing.latest("gerrit", "log")[0].json()


def test_object_ids_sort_as_text(tmp_path):
    with new_store(tmp_path) as landing:
        with landing.run("ado") as run:
            for wi_id in (9, 100, 10):
                run.put_json("updates", wi_id, {"id": wi_id})
        assert [r.object_id for r in landing.latest("ado", "updates")] == ["10", "100", "9"]


def test_snapshot_hides_a_run_committed_by_another_writer(tmp_path):
    with new_store(tmp_path) as writer:
        with writer.run("ado") as run:
            run.put_json("updates", 1, {"rev": 1})
        with LandingStore.open(tmp_path / "landing.sqlite", readonly=True) as reader:
            with reader.snapshot():
                # Committed after the snapshot began but before its first read.
                with writer.run("ado") as run:
                    run.put_json("updates", 1, {"rev": 2})
                first = reader.latest("ado", "updates")
                with writer.run("ado") as run:
                    run.put_json("updates", 1, {"rev": 3})
                again = reader.latest("ado", "updates")
            assert first == again
            assert first[0].json() == {"rev": 1}
            assert reader.latest("ado", "updates")[0].json() == {"rev": 3}


def test_a_second_writer_gets_a_landing_error_after_the_timeout(tmp_path):
    with new_store(tmp_path) as first:
        with LandingStore.open(tmp_path / "landing.sqlite", timeout=0.1) as second:
            with first.run("ado"):
                with pytest.raises(LandingError, match="cannot start a run"), second.run("x"):
                    pass
            with second.run("gerrit") as run:
                run.put("change", 1, b"{}")
        assert [r.source for r in first.runs()] == ["ado", "gerrit"]


def test_record_json_refuses_a_body_that_is_not_utf8(tmp_path):
    with new_store(tmp_path) as landing:
        with landing.run("logs") as run:
            run.put("excerpt", "x", b"\xff")
        with pytest.raises(LandingError, match="not UTF-8"):
            landing.latest("logs", "excerpt")[0].json()


def test_a_negative_id_cannot_be_inserted(tmp_path):
    new_store(tmp_path).close()
    db = sqlite3.connect(tmp_path / "landing.sqlite")
    with pytest.raises(sqlite3.IntegrityError, match="CHECK"):
        db.execute(
            "INSERT INTO run (id, source, started_at, params, meta)"
            " VALUES (-1, 'a', 'x', '{}', '{}')"
        )
    db.close()
