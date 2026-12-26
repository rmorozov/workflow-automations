"""ADO landing for cycle time (CT-022): ID sources, idempotent landing, no identity values."""

import io
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS

import pytest

from workflow_automations.ado_common.updates import IdentityFieldError
from workflow_automations.cycle_time.ingest import ado
from workflow_automations.cycle_time.store import LandingStore

BASE = "https://ado.example.test/coll/_apis/wit/workItems"
UID_SRS = "0190b2c4-5e6f-7a1b-8c2d-3e4f5a6b7c8d"  # synthetic UUIDv7
# Identity values in the server's answer that must never reach the store.
SECRETS = (
    "Alice Example",
    "alice@example.test",
    "alice_example_test",
    "CORP\\\\alice",
    "Bob Example",
)
ALICE = {"displayName": "Alice Example", "uniqueName": "alice@example.test"}


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 29, tzinfo=UTC)

    def __call__(self):
        self.now += timedelta(seconds=1)
        return self.now


def ch(old, new):
    return NS(old_value=old, new_value=new)


def upd(rev, day, relations=None, **fields):
    """One ADO update (revision) on a December 2026 day; ``__`` spells a dot."""
    fields = {k.replace("__", "."): v for k, v in fields.items()}
    fields["System.ChangedDate"] = ch(None, f"2026-12-{day:02d}T09:{rev:02d}:00Z")
    # Identity fields arrive in every real update; they are never requested.
    fields["System.ChangedBy"] = ch(None, ALICE)
    fields["System.AssignedTo"] = ch(None, "Bob Example <CORP\\bob>")
    return NS(rev=rev, fields=fields, relations=relations, revised_by=ALICE, id=rev)


def rel(target, rel_type="System.LinkTypes.Hierarchy-Reverse", comment=None):
    url = target if "://" in str(target) else f"{BASE}/{target}"
    attributes = {"isLocked": False, "comment": comment or ""}
    return NS(rel=rel_type, url=url, attributes=attributes)


def first(rev_type, title, state="Proposed", iteration="Platform\\Backlog", rank=None, **extra):
    return upd(
        1,
        1,
        System__State=ch(None, state),
        System__WorkItemType=ch(None, rev_type),
        System__Title=ch(None, title),
        System__CreatedDate=ch(None, "2026-12-01T09:01:00Z"),
        System__AreaPath=ch(None, "Platform\\Kernel"),
        System__IterationPath=ch(None, iteration),
        System__Tags=ch(None, None),
        Microsoft__VSTS__Common__BusinessValue=ch(None, rank),
        **extra,
    )


def task_updates():
    """Task 11: iteration moved twice, a tag added, its parent link removed, rank changed."""
    return [
        first("Task", "Synthetic task 11", relations=NS(added=[rel(501)], removed=None)),
        upd(
            2,
            2,
            System__State=ch("Proposed", "Active"),
            System__IterationPath=ch("Platform\\Backlog", "Platform\\2027\\R1"),
        ),
        upd(
            3,
            3,
            System__IterationPath=ch("Platform\\2027\\R1", "Platform\\2027\\R2"),
            System__Tags=ch(None, "must-must"),
        ),
        upd(
            4,
            4,
            relations=NS(
                added=[
                    rel("vstfs:///Git/Commit/abc", "ArtifactLink"),
                    rel("mailto:alice@example.test", "Hyperlink"),
                    rel(
                        "https://share.example.test/personal/alice_example_test/a.docx", "Hyperlink"
                    ),
                ],
                removed=[rel(501)],
            ),
        ),
        upd(5, 5, Microsoft__VSTS__Common__BusinessValue=ch(3, 1)),
        upd(6, 6, System__State=ch("Active", "Closed")),
    ]


UPDATES = {
    11: task_updates(),
    12: [
        first("Task", "[Decomposition] split SRS 501"),
        upd(2, 3, System__State=ch("Proposed", "Closed")),
    ],
    13: [first("Bug", "Synthetic bug"), upd(2, 4, System__State=ch("Proposed", "Active"))],
    501: [
        first(
            "Requirement",
            "Synthetic SRS",
            Custom__OriginDate=ch(None, "2026-11-20T00:00:00Z"),
            Custom__OriginKind=ch(None, "Customer email"),
        )
    ],
    900: [first("Feature", "Synthetic BRQ", rank=2)],
}


class MissingError(Exception):
    def __init__(self, message):
        super().__init__(message)
        self.message = message


class FakeAdo:
    """``get_updates`` and ``query_by_id`` shaped like the SDK's WorkItemTrackingClient."""

    def __init__(self, updates=None, queries=None):
        self.updates = UPDATES if updates is None else updates
        self.queries = queries or {"q-tasks": [12, 900]}
        self.calls = []

    def get_updates(self, id, project=None, top=None, skip=None):
        self.calls.append(id)
        if id not in self.updates:
            raise MissingError(f"TF401232: Work item {id} does not exist.")
        return self.updates[id][skip : skip + top]

    def query_by_id(self, id):
        refs = [NS(id=i) for i in self.queries[id]]
        return NS(work_items=refs, work_item_relations=None)


FIELDS = ado.AdoFields(origin_date="Custom.OriginDate", origin_kind="Custom.OriginKind")


@pytest.fixture
def store(tmp_path):
    with LandingStore.create(tmp_path / "landing.sqlite", clock=Clock()) as landing:
        yield landing


@pytest.fixture
def sources(tmp_path):
    id_file = tmp_path / "ids.txt"
    id_file.write_text("# synthetic\n11\n#13\n\n", encoding="utf-8")
    spec = tmp_path / "spec_items.tsv"
    spec.write_text(
        "uid\tado_id\tnumber\ttype\tparent_uid\tfeature_uid\tarea\ttier\n"
        f"{UID_SRS}\t501\tSRS-1\tRequirement\t\t\tkernel\t\n"
        "0190b2c4-5e70-7d2e-9f30-415263748596\t\tSRS-2\tRequirement\t\t\tkernel\t\n",
        encoding="utf-8",
    )
    return id_file, spec


def land_all(store, sources, client=None):
    id_file, spec = sources
    return ado.land(
        store,
        client or FakeAdo(),
        ids=ado.read_id_file(id_file),
        queries=["q-tasks"],
        spec_items=ado.read_spec_items(spec),
        fields=FIELDS,
        project="Platform",
    )


def dump(store):
    out = io.BytesIO()
    store.dump(out)
    return out.getvalue().decode("utf-8")


def test_lands_every_source_twice_without_new_rows_and_no_identity(store, sources):
    first_run = land_all(store, sources)
    assert first_run.landed == [11, 13, 12, 900, 501]
    assert first_run.new == 5 and first_run.missing == []
    again = land_all(store, sources)
    assert again.new == 0
    payloads = store._db.execute("SELECT COUNT(*) FROM payload").fetchone()[0]
    assert payloads == 5
    assert len(store.runs(ado.SOURCE)) == 2
    text = dump(store)
    for secret in SECRETS:
        assert secret not in text
    assert "System.ChangedBy" not in text and "System.AssignedTo" not in text
    assert "comment" not in text  # link comments are free text
    params = store.runs(ado.SOURCE)[0].params
    assert params["ids"] == [11, 12, 13, 501, 900]
    assert params["queries"] == ["q-tasks"] and params["spec_items"] is True
    assert "Custom.OriginDate" in params["fields"]


def test_each_id_is_fetched_once(store, sources):
    client = FakeAdo(queries={"q-tasks": [11, 12, 11]})
    land_all(store, sources, client)
    assert sorted(client.calls) == [11, 12, 13, 501]


def test_read_items_gives_ct001_changes_back(store, sources):
    land_all(store, sources)
    items = {i.id: i for i in ado.read_items(store)}
    assert set(items) == {11, 12, 13, 501, 900}
    task = items[11]
    assert [c.new_value for c in task.values("system.iterationpath")] == [
        "Platform\\Backlog",
        "Platform\\2027\\R1",
        "Platform\\2027\\R2",
    ]
    assert task.current(ado.FIELD_TYPE) == "Task"
    assert [(link.rev, link.action, link.target_id) for link in task.links] == [
        (1, "added", 501),
        (4, "added", None),
        (4, "added", None),
        (4, "added", None),
        (4, "removed", 501),
    ]
    assert [link.url for link in task.links if link.target_id is None] == [
        "vstfs:///Git/Commit/abc",
        None,
        None,
    ]
    assert task.requested("custom.origindate")


def test_missing_work_item_is_listed_in_the_run(store):
    result = ado.land(store, FakeAdo(), ids=[11, 404], fields=FIELDS)
    assert result.landed == [11] and result.missing == [404]
    assert store.runs(ado.SOURCE)[0].params["missing"] == [404]


def test_identity_value_in_a_requested_field_lands_nothing(store):
    updates = {11: [first("Task", "x", Custom__Owner=ch(None, ALICE))]}
    with pytest.raises(IdentityFieldError):
        ado.land(store, FakeAdo(updates), ids=[11], fields=ado.AdoFields(extra=("Custom.Owner",)))
    assert store.runs(ado.SOURCE) == []


def test_identity_field_cannot_be_configured(store):
    with pytest.raises(IdentityFieldError):
        ado.land(store, FakeAdo(), ids=[11], fields=ado.AdoFields(team="System.AssignedTo"))


def test_id_file_refuses_anything_but_ids(tmp_path):
    path = tmp_path / "ids.txt"
    path.write_text("11\n12 13\n", encoding="utf-8")
    with pytest.raises(ado.AdoIngestError, match=":2:"):
        ado.read_id_file(path)
    path.write_text("# a comment\n#7\n7\n0008\n", encoding="utf-8")
    assert ado.read_id_file(path) == [7, 8]


def test_spec_items_need_uid_and_ado_id_columns(tmp_path, sources):
    _, spec = sources
    assert ado.read_spec_items(spec) == {501: UID_SRS}
    bad = tmp_path / "bad.tsv"
    bad.write_text("uid\tnumber\n", encoding="utf-8")
    with pytest.raises(ado.AdoIngestError, match="ado_id"):
        ado.read_spec_items(bad)


def test_a_payload_of_another_schema_is_refused():
    with pytest.raises(ado.AdoIngestError, match="not a"):
        ado.parse_payload({"id": 1, "fields": []})


@pytest.mark.parametrize(
    "value",
    [
        [{"uniqueName": "a@b.test"}],
        ["Alice Example <alice@example.test>"],
        {"who": "Alice Example <alice@example.test>"},
    ],
)
def test_nested_identity_in_a_field_value_lands_nothing(store, value):
    updates = {11: [first("Task", "x", Custom__Team=ch(None, value))]}
    with pytest.raises(IdentityFieldError, match="nested"):
        ado.land(store, FakeAdo(updates), ids=[11], fields=ado.AdoFields(extra=("Custom.Team",)))
    assert store.runs(ado.SOURCE) == []


def test_attachment_file_name_is_not_landed(store):
    attachment = NS(
        rel="AttachedFile",
        url="https://ado.example.test/coll/_apis/wit/attachments/1",
        attributes={"name": "alice_example_test-notes.docx"},
    )
    updates = {11: [first("Task", "x", relations=NS(added=[attachment], removed=None))]}
    ado.land(store, FakeAdo(updates), ids=[11])
    assert "alice_example_test" not in dump(store)


def test_id_file_with_a_byte_order_mark(tmp_path):
    path = tmp_path / "ids.txt"
    path.write_bytes("\ufeff11\n".encode())
    assert ado.read_id_file(path) == [11]
    tsv = tmp_path / "spec_items.tsv"
    tsv.write_bytes("\ufeffuid\tado_id\nu1\t501\n".encode())
    assert ado.read_spec_items(tsv) == {501: "u1"}
