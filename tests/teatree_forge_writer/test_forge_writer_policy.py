"""The forge writer admits comments, resolves, issues, labels, image uploads, approvals and merges, and nothing else."""

import pytest

from teatree.forge_writer.policy import PRODUCT_WRITE_KINDS, PolicyRefusalError, admit

PROJECT = "projects/example-group%2Fexample-product"


@pytest.mark.parametrize(
    ("method", "endpoint", "kind"),
    [
        ("POST", f"{PROJECT}/merge_requests/7/notes", "note"),
        ("POST", f"{PROJECT}/issues/7/notes", "note"),
        ("POST", f"{PROJECT}/merge_requests/7/discussions/0af3/notes", "note"),
        ("PUT", f"{PROJECT}/merge_requests/7/notes/91", "note_edit"),
        ("PUT", f"{PROJECT}/issues/7/notes/91", "note_edit"),
        ("POST", f"{PROJECT}/merge_requests/7/discussions", "discussion"),
        ("POST", f"{PROJECT}/merge_requests/7/draft_notes", "draft_note"),
        ("PUT", f"{PROJECT}/merge_requests/7/draft_notes/3", "note_edit"),
        ("POST", f"{PROJECT}/merge_requests/7/draft_notes/bulk_publish", "publish_drafts"),
        ("PUT", f"{PROJECT}/merge_requests/7/draft_notes/3/publish", "publish_drafts"),
        ("DELETE", f"{PROJECT}/merge_requests/7/notes/91", "note_delete"),
        ("DELETE", f"{PROJECT}/issues/7/notes/91", "note_delete"),
        ("DELETE", f"{PROJECT}/merge_requests/7/draft_notes/3", "note_delete"),
        ("PUT", f"{PROJECT}/merge_requests/7/discussions/0af3", "resolve"),
        ("PUT", f"{PROJECT}/merge_requests/7/discussions/0af3/notes/5", "resolve"),
        ("POST", f"{PROJECT}/merge_requests/7/approve", "approve"),
        ("POST", f"{PROJECT}/merge_requests/7/unapprove", "unapprove"),
        ("PUT", f"{PROJECT}/merge_requests/7/merge", "merge"),
        ("POST", f"{PROJECT}/issues", "issue_create"),
        ("PUT", f"{PROJECT}/issues/7", "issue_edit"),
        ("POST", f"{PROJECT}/labels", "label"),
        ("PUT", f"{PROJECT}/labels/needs%20review", "label"),
        ("DELETE", f"{PROJECT}/labels/needs%20review", "label"),
        ("POST", f"{PROJECT}/uploads", "upload"),
        ("post", f"{PROJECT}/merge_requests/7/notes", "note"),
        ("POST", f"/{PROJECT}/merge_requests/7/notes", "note"),
    ],
)
def test_a_comment_kind_is_admitted_with_its_project(method: str, endpoint: str, kind: str) -> None:
    admitted = admit(method, endpoint)

    assert (admitted.kind, admitted.project_ref) == (kind, "example-group%2Fexample-product")


@pytest.mark.parametrize(
    ("endpoint", "item"),
    [
        (f"{PROJECT}/merge_requests/7/notes", "merge_requests/7"),
        (f"{PROJECT}/issues/12/notes/91", "issues/12"),
        (f"{PROJECT}/merge_requests/3/discussions/0af3/notes", "merge_requests/3"),
        (f"{PROJECT}/merge_requests/3/draft_notes/bulk_publish", "merge_requests/3"),
        (f"{PROJECT}/merge_requests/3/approve", "merge_requests/3"),
        (f"{PROJECT}/issues", "issues"),
        (f"{PROJECT}/labels", "labels"),
        (f"{PROJECT}/uploads", "uploads"),
    ],
)
def test_the_item_a_write_is_on_is_named_whatever_the_route(endpoint: str, item: str) -> None:
    method = "PUT" if endpoint.endswith("/91") else "POST"

    assert admit(method, endpoint).item == item


@pytest.mark.parametrize("collection", ["merge_requests", "issues"])
@pytest.mark.parametrize("number", ["7", "07", "007", "0007"])
def test_an_item_is_one_item_however_many_zeros_lead_its_number(collection: str, number: str) -> None:
    assert admit("POST", f"{PROJECT}/{collection}/{number}/notes").item == f"{collection}/7"


def test_an_item_number_of_zeros_alone_stays_zero() -> None:
    assert admit("POST", f"{PROJECT}/issues/000/notes").item == "issues/0"


def test_a_numeric_project_is_admitted_as_written() -> None:
    assert admit("POST", "projects/1001/merge_requests/7/notes").project_ref == "1001"


@pytest.mark.parametrize(
    ("method", "endpoint"),
    [
        ("PUT", f"{PROJECT}/merge_requests/7"),
        ("POST", f"{PROJECT}/merge_requests"),
        ("PUT", f"{PROJECT}/uploads"),
        ("POST", f"{PROJECT}/uploads/1"),
        ("POST", f"{PROJECT}/pipelines"),
        ("DELETE", f"{PROJECT}/merge_requests/7"),
        ("DELETE", f"{PROJECT}/issues/7"),
        ("POST", f"{PROJECT}/merge_requests/7/discussions/0af3/resolve"),
        ("GET", f"{PROJECT}/merge_requests/7/notes"),
        ("PUT", f"{PROJECT}/merge_requests/7/notes"),
        ("POST", f"{PROJECT}/merge_requests/7/notes/91"),
        ("POST", f"{PROJECT}/issues/7/discussions"),
        ("GRAPHQL", ""),
        ("graphql", "graphql"),
        ("", f"{PROJECT}/merge_requests/7/notes"),
    ],
)
def test_anything_the_writer_does_not_send_is_refused(method: str, endpoint: str) -> None:
    with pytest.raises(PolicyRefusalError):
        admit(method, endpoint)


@pytest.mark.parametrize(
    "endpoint",
    [
        "https://gitlab.com/api/v4/projects/example-group%2Fexample-product/merge_requests/7/notes",
        "//evil.example/projects/example-group%2Fexample-product/merge_requests/7/notes",
        "http://evil.example/projects/a%2Fb/merge_requests/7/notes",
        f"{PROJECT}/merge_requests/7/notes?labels=x",
        f"{PROJECT}/merge_requests/7/notes#fragment",
        f"{PROJECT}/merge_requests/7/notes\n",
        f"{PROJECT}/merge_requests/7/notes ",
        f"{PROJECT}/merge_requests/7/notes/../../../approve",
        "projects/../groups/x/merge_requests/7/notes",
        "projects/%2E%2E%2Fb/merge_requests/7/notes",
        "projects/example-group%2F..%2Fb/merge_requests/7/notes",
        "projects/example-product/merge_requests/7/notes",
        "projects/example-group%252Fexample-product/merge_requests/7/notes",
        "projects//merge_requests/7/notes",
        "groups/example-group/merge_requests/7/notes",
        "user",
        "",
    ],
)
def test_an_endpoint_that_leaves_the_project_comment_routes_is_refused(endpoint: str) -> None:
    with pytest.raises(PolicyRefusalError):
        admit("POST", endpoint)


def test_the_kinds_the_writer_admits() -> None:
    assert (
        frozenset(
            {
                "note",
                "note_edit",
                "note_delete",
                "discussion",
                "draft_note",
                "publish_drafts",
                "resolve",
                "approve",
                "unapprove",
                "merge",
                "auto_merge_cancel",
                "issue_create",
                "issue_edit",
                "label",
                "upload",
            }
        )
        == PRODUCT_WRITE_KINDS
    )


@pytest.mark.parametrize(
    "method", ["X" * 5000, "POST\nrefused note on example-group/example-product: forged"], ids=["long", "newline"]
)
def test_a_refusal_echoes_a_bounded_single_line_of_the_method_the_caller_chose(method: str) -> None:
    with pytest.raises(PolicyRefusalError) as raised:
        admit(method, f"{PROJECT}/merge_requests/7/approve")

    reason = str(raised.value)
    assert len(reason) < 250
    assert "\n" not in reason
