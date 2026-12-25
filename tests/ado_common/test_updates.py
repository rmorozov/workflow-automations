"""Work item field history from the ADO updates API, against a fake SDK client."""

from types import SimpleNamespace as NS

import pytest

from workflow_automations.ado_common.updates import (
    DEFAULT_FIELDS,
    FieldChange,
    IdentityFieldError,
    LinkChange,
    check_fields,
    fetch_history,
    is_missing_error,
)

BASE = "https://ado.example.test/coll/_apis/wit/workItems"


def change(old, new):
    return NS(old_value=old, new_value=new)


def update(rev, date, relations=None, revised_by=None, **fields):
    fields = {k.replace("__", "."): v for k, v in fields.items()}
    fields["System.ChangedDate"] = change(None, date)
    return NS(rev=rev, fields=fields, relations=relations, revised_by=revised_by, revised_date=None)


def link(rel, target, name=None, comment=None):
    attributes = {"isLocked": False}
    if name:
        attributes["name"] = name
    if comment:
        attributes["comment"] = comment
    return NS(
        rel=rel, url=target if "://" in str(target) else f"{BASE}/{target}", attributes=attributes
    )


class MissingError(Exception):
    """Shaped like azure.devops.exceptions.AzureDevOpsServiceError."""

    def __init__(self, message, type_key=None):
        super().__init__(message)
        self.message = message
        self.type_key = type_key


class FakeClient:
    def __init__(self, updates, errors=None):
        self.updates = updates
        self.errors = errors or {}
        self.calls = []

    def get_updates(self, id, project=None, top=None, skip=None):
        self.calls.append((id, project, top, skip))
        if id in self.errors:
            raise self.errors[id]
        items = self.updates.get(id, [])
        return items[skip : skip + top]


def test_state_history_in_revision_order_with_same_second_revisions():
    client = FakeClient(
        {
            7: [
                update(1, "2026-01-05T09:00:00Z", System__State=change(None, "Proposed")),
                update(3, "2026-01-06T10:00:00.000Z", System__State=change("Active", "Resolved")),
                update(2, "2026-01-06T10:00:00.000Z", System__State=change("Proposed", "Active")),
            ]
        }
    )
    history = fetch_history(client, [7])
    assert DEFAULT_FIELDS == ("System.State",)
    assert history.fields == [
        FieldChange(7, 1, "2026-01-05T09:00:00Z", "System.State", None, "Proposed"),
        FieldChange(7, 2, "2026-01-06T10:00:00.000Z", "System.State", "Proposed", "Active"),
        FieldChange(7, 3, "2026-01-06T10:00:00.000Z", "System.State", "Active", "Resolved"),
    ]
    assert history.links == [] and history.missing == []


def test_missing_work_item_is_reported_not_raised():
    client = FakeClient(
        {8: [update(1, "2026-01-01T00:00:00Z", System__State=change(None, "Proposed"))]},
        errors={
            5: MissingError(
                "TF401232: Work item 5 does not exist, or you do not have permissions."
            ),
            6: MissingError("denied", type_key="WorkItemUnauthorizedAccessException"),
        },
    )
    history = fetch_history(client, [5, 8, 6])
    assert history.missing == [5, 6]
    assert [c.work_item_id for c in history.fields] == [8]


def test_other_errors_propagate():
    client = FakeClient({}, errors={5: RuntimeError("connection reset")})
    with pytest.raises(RuntimeError, match="connection reset"):
        fetch_history(client, [5])
    assert not is_missing_error(RuntimeError("TF400813: not authorized"))


def test_iteration_tags_links_and_rank_come_back_in_order():
    fields = ["System.IterationPath", "System.Tags", "Microsoft.VSTS.Common.BusinessValue"]
    client = FakeClient(
        {
            11: [
                update(
                    1,
                    "2026-02-01T08:00:00Z",
                    System__IterationPath=change(None, r"OS\S1"),
                    System__State=change(None, "Proposed"),
                    relations=NS(added=[link("System.LinkTypes.Hierarchy-Reverse", 10)]),
                ),
                update(2, "2026-02-02T08:00:00Z", System__Tags=change("api", "api; must-must")),
                update(3, "2026-02-03T08:00:00Z", System__IterationPath=change(r"OS\S1", r"OS\S2")),
                update(
                    4,
                    "2026-02-04T08:00:00Z",
                    Microsoft__VSTS__Common__BusinessValue=change(3, 1),
                    relations=NS(
                        removed=[
                            link("System.LinkTypes.Hierarchy-Reverse", 10, comment="Ann moved it")
                        ],
                        added=[
                            link(
                                "ArtifactLink",
                                "vstfs:///Git/Commit/x%2Fy%2Fabc",
                                name="Fixed in Commit",
                            )
                        ],
                        updated=[link("System.LinkTypes.Related", 12)],
                    ),
                ),
                update(5, "2026-02-05T08:00:00Z", System__IterationPath=change(r"OS\S2", r"OS\S3")),
            ]
        }
    )
    history = fetch_history(client, [11], fields=fields, links=True)
    assert [(c.rev, c.field, c.old_value, c.new_value) for c in history.fields] == [
        (1, "System.IterationPath", None, r"OS\S1"),
        (2, "System.Tags", "api", "api; must-must"),
        (3, "System.IterationPath", r"OS\S1", r"OS\S2"),
        (4, "Microsoft.VSTS.Common.BusinessValue", 3, 1),
        (5, "System.IterationPath", r"OS\S2", r"OS\S3"),
    ]
    hier = "System.LinkTypes.Hierarchy-Reverse"
    commit = "vstfs:///Git/Commit/x%2Fy%2Fabc"
    assert history.links == [
        LinkChange(11, 1, "2026-02-01T08:00:00Z", "added", hier, f"{BASE}/10", 10, None),
        LinkChange(
            11, 4, "2026-02-04T08:00:00Z", "added", "ArtifactLink", commit, None, "Fixed in Commit"
        ),
        LinkChange(11, 4, "2026-02-04T08:00:00Z", "removed", hier, f"{BASE}/10", 10, None),
    ]


def test_links_are_left_out_unless_asked():
    client = FakeClient(
        {
            1: [
                update(
                    1,
                    "2026-01-01T00:00:00Z",
                    relations=NS(added=[link("System.LinkTypes.Related", 2)]),
                )
            ]
        }
    )
    assert fetch_history(client, [1]).links == []


@pytest.mark.parametrize("name", ["System.ChangedBy", "System.AssignedTo", "System.CreatedBy"])
def test_identity_field_is_refused(name):
    client = FakeClient({})
    with pytest.raises(IdentityFieldError, match=name):
        fetch_history(client, [1], fields=["System.State", name])
    assert client.calls == []


def test_identity_value_in_a_requested_field_is_refused():
    person = {"displayName": "Ann Example", "uniqueName": "ann@example.test"}
    client = FakeClient(
        {1: [update(1, "2026-01-01T00:00:00Z", Custom__Owner=change(None, person))]}
    )
    with pytest.raises(IdentityFieldError, match="Custom.Owner"):
        fetch_history(client, [1], fields=["Custom.Owner"])


def test_revision_author_never_appears():
    author = NS(display_name="Ann Example", unique_name="ann@example.test")
    client = FakeClient(
        {
            1: [
                update(
                    1,
                    "2026-01-01T00:00:00Z",
                    revised_by=author,
                    System__State=change(None, "Proposed"),
                    System__ChangedBy=change(None, {"uniqueName": "ann@example.test"}),
                )
            ]
        }
    )
    history = fetch_history(client, [1])
    assert "ann@example.test" not in repr(history) and "Ann" not in repr(history)


def test_updates_are_paged_until_a_short_page_and_ids_fetched_once():
    updates = [
        update(r, f"2026-01-01T00:00:{r:02d}Z", System__State=change("A", "B")) for r in range(1, 6)
    ]
    client = FakeClient({3: updates})
    history = fetch_history(client, [3, 3], project="OS", page_size=2)
    assert [c.rev for c in history.fields] == [1, 2, 3, 4, 5]
    assert client.calls == [(3, "OS", 2, 0), (3, "OS", 2, 2), (3, "OS", 2, 4)]


def test_exact_page_multiple_reads_one_empty_page():
    updates = [update(r, "2026-01-01T00:00:00Z", System__State=change("A", "B")) for r in (1, 2)]
    client = FakeClient({3: updates})
    assert len(fetch_history(client, [3], page_size=2).fields) == 2
    assert [c[3] for c in client.calls] == [0, 2]


@pytest.mark.parametrize("size", [0, 201])
def test_page_size_must_be_within_the_ado_limit(size):
    with pytest.raises(ValueError, match="page size"):
        fetch_history(FakeClient({}), [1], page_size=size)


def test_check_fields_dedupes_and_rejects_empty_or_blank():
    assert check_fields(["System.Tags", "System.State", "System.Tags"]) == (
        "System.Tags",
        "System.State",
    )
    with pytest.raises(ValueError, match="at least one"):
        check_fields([])
    with pytest.raises(ValueError, match="invalid field"):
        check_fields(["System.State", " "])


def test_field_names_are_case_insensitive_for_matching_and_refusal():
    client = FakeClient(
        {1: [update(1, "2026-01-01T00:00:00Z", System__State=change(None, "Active"))]}
    )
    history = fetch_history(client, [1], fields=["system.state", "System.State"])
    assert [(c.field, c.new_value) for c in history.fields] == [("System.State", "Active")]
    with pytest.raises(IdentityFieldError, match="system.changedby"):
        check_fields(["system.changedby"])


def test_authorized_date_stands_in_when_changed_date_is_absent():
    upd = update(2, None, relations=NS(added=[link("System.LinkTypes.Related", 4)]))
    del upd.fields["System.ChangedDate"]
    upd.fields["System.AuthorizedDate"] = change(None, "2026-03-01T12:00:00Z")
    history = fetch_history(FakeClient({1: [upd]}), [1], links=True)
    assert history.links[0].changed_date == "2026-03-01T12:00:00Z"


@pytest.mark.parametrize("person", [r"Ann Example <EXAMPLE\ann>", "Ann Example <ann@example.test>"])
def test_identity_as_text_is_refused_and_named_with_the_work_item(person):
    client = FakeClient(
        {9: [update(3, "2026-01-01T00:00:00Z", Custom__Owner=change(None, person))]}
    )
    with pytest.raises(IdentityFieldError, match="work item 9 rev 3: field Custom.Owner"):
        fetch_history(client, [9], fields=["Custom.Owner"])


def test_a_server_that_ignores_skip_does_not_loop():
    page = [update(r, "2026-01-01T00:00:00Z", System__State=change("A", "B")) for r in (1, 2)]

    class IgnoresSkip(FakeClient):
        def get_updates(self, id, project=None, top=None, skip=None):
            self.calls.append((id, project, top, skip))
            if len(self.calls) > 3:
                raise AssertionError("paging did not stop")
            return page

    client = IgnoresSkip({})
    assert [c.rev for c in fetch_history(client, [1], page_size=2).fields] == [1, 2]
    assert len(client.calls) == 2


def test_free_text_with_an_autolink_is_not_an_identity():
    text = "<p>Ask <ann@example.test> or see <https://host.test/a@b></p>"
    client = FakeClient(
        {1: [update(1, "2026-01-01T00:00:00Z", System__Description=change(None, text))]}
    )
    assert fetch_history(client, [1], fields=["System.Description"]).fields[0].new_value == text


def test_updates_sharing_a_rev_are_kept_and_skip_counts_what_was_received():
    updates = [
        NS(**vars(update(r, "2026-01-01T00:00:00Z", System__State=change("A", str(i)))), id=i)
        for i, r in enumerate([1, 2, 2, 3], start=1)
    ]
    client = FakeClient({1: updates})
    history = fetch_history(client, [1], page_size=2)
    assert [c.new_value for c in history.fields] == ["1", "2", "3", "4"]
    assert [c[3] for c in client.calls] == [0, 2, 4]


def test_a_single_string_for_fields_is_refused():
    with pytest.raises(ValueError, match="not one string"):
        check_fields("System.State")
