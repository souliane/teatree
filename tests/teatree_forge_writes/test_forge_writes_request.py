from urllib.parse import quote

import pytest

from teatree.forge_writes.request import WriteRequest, classify
from tests._factory_label_forge_kit import BILLINGAPI

PROJECT = "projects/42"
BY_PATH = f"projects/{quote(BILLINGAPI, safe='')}"
PATH = BILLINGAPI
REPO = "repos/example-owner/example-repo"


_GITLAB_WRITES = [
    ("POST", f"{PROJECT}/merge_requests/7/notes", "note", "mr", 7),
    ("POST", f"{PROJECT}/issues/8/notes", "note", "issue", 8),
    ("PUT", f"{PROJECT}/merge_requests/7/notes/900", "note_edit", "mr", 7),
    ("PUT", f"{PROJECT}/issues/8/notes/900", "note_edit", "issue", 8),
    ("DELETE", f"{PROJECT}/merge_requests/7/notes/900", "note_delete", "mr", 7),
    ("DELETE", f"{PROJECT}/issues/8/notes/900", "note_delete", "issue", 8),
    ("POST", f"{PROJECT}/merge_requests/7/discussions", "discussion", "mr", 7),
    ("POST", f"{PROJECT}/merge_requests/7/discussions/abc123/notes", "note", "mr", 7),
    ("PUT", f"{PROJECT}/merge_requests/7/discussions/abc123?resolved=true", "resolve", "mr", 7),
    ("POST", f"{PROJECT}/merge_requests/7/draft_notes", "draft_note", "mr", 7),
    ("PUT", f"{PROJECT}/merge_requests/7/draft_notes/55", "note_edit", "mr", 7),
    ("DELETE", f"{PROJECT}/merge_requests/7/draft_notes/55", "note_delete", "mr", 7),
    ("POST", f"{PROJECT}/merge_requests/7/draft_notes/bulk_publish", "publish_drafts", "mr", 7),
    ("PUT", f"{PROJECT}/merge_requests/7/draft_notes/55/publish", "publish_drafts", "mr", 7),
    ("POST", f"{PROJECT}/merge_requests/7/approve", "approve", "mr", 7),
    ("POST", f"{PROJECT}/merge_requests/7/unapprove", "unapprove", "mr", 7),
    ("PUT", f"{PROJECT}/merge_requests/7/merge", "merge", "mr", 7),
    ("POST", f"{PROJECT}/merge_requests", "mr_create", "", None),
    ("PUT", f"{PROJECT}/merge_requests/7", "mr_edit", "mr", 7),
    ("DELETE", f"{PROJECT}/merge_requests/7", "item_delete", "mr", 7),
    ("POST", f"{PROJECT}/issues", "issue_create", "", None),
    ("PUT", f"{PROJECT}/issues/8", "issue_edit", "issue", 8),
    ("DELETE", f"{PROJECT}/issues/8", "item_delete", "issue", 8),
    ("POST", f"{PROJECT}/pipelines/5/cancel", "pipeline_cancel", "", None),
    ("POST", f"{PROJECT}/pipeline", "pipeline_create", "", None),
    ("POST", f"{PROJECT}/uploads", "upload", "", None),
    ("POST", f"{PROJECT}/something/new", "other", "", None),
    ("PUT", f"{PROJECT}/merge_requests/7/rebase", "item_other", "mr", 7),
    ("POST", f"{PROJECT}/issues/8/move", "item_other", "issue", 8),
    ("GRAPHQL", f"{PROJECT}/issues/8/graphql", "graphql_mutation", "", None),
    ("GRAPHQL", f"{PROJECT}/graphql", "unsafe_path", "", None),
]
_GITHUB_WRITES = [
    ("POST", f"{REPO}/issues", "issue_create", "", None),
    ("PATCH", f"{REPO}/issues/8", "issue_edit", "issue", 8),
    ("POST", f"{REPO}/issues/8/comments", "note", "issue", 8),
    ("PATCH", f"{REPO}/issues/comments/900", "note_edit", "", None),
    ("DELETE", f"{REPO}/issues/comments/900", "note_delete", "", None),
    ("POST", f"{REPO}/issues/8/labels", "label_add", "issue", 8),
    ("DELETE", f"{REPO}/issues/8/labels/factory%3A%3Ax", "label_remove", "issue", 8),
    ("POST", f"{REPO}/issues/8/assignees", "assignee_add", "issue", 8),
    ("POST", f"{REPO}/pulls", "mr_create", "", None),
    ("PATCH", f"{REPO}/pulls/7", "mr_edit", "mr", 7),
    ("POST", f"{REPO}/pulls/7/reviews", "review", "mr", 7),
    ("POST", f"{REPO}/pulls/7/comments", "note", "mr", 7),
    ("PATCH", f"{REPO}/pulls/comments/900", "note_edit", "", None),
    ("DELETE", f"{REPO}/pulls/comments/900", "note_delete", "", None),
    ("PUT", f"{REPO}/pulls/7/merge", "merge", "mr", 7),
    ("GRAPHQL", "graphql", "graphql_mutation", "", None),
    ("POST", f"{REPO}/hooks", "hook_create", "", None),
    ("POST", f"{REPO}/keys", "other", "", None),
    ("PUT", f"{REPO}/contents/README.md", "other", "", None),
]


@pytest.mark.parametrize(
    ("forge", "write"),
    [*(("gitlab", row) for row in _GITLAB_WRITES), *(("github", row) for row in _GITHUB_WRITES)],
)
def test_classify_names_the_kind_and_the_item_of_every_coded_write(
    forge: str, write: tuple[str, str, str, str, int | None]
) -> None:
    method, endpoint, *expected = write

    request = classify(method, endpoint, forge=forge)

    assert [request.kind, request.item_kind, request.item_iid] == expected
    assert request.forge == forge


@pytest.mark.parametrize(
    ("forge", "method", "endpoint", "checked"),
    [
        ("gitlab", "PUT", f"{PROJECT}/merge_requests/7/notes/900", False),
        ("gitlab", "DELETE", f"{PROJECT}/issues/8/notes/900", False),
        ("github", "PATCH", f"{REPO}/issues/comments/900", True),
        ("github", "DELETE", f"{REPO}/pulls/comments/900", True),
        ("github", "POST", f"{REPO}/issues/8/comments", False),
    ],
)
def test_the_route_row_says_whether_the_comment_author_is_checked(
    forge: str, method: str, endpoint: str, *, checked: bool
) -> None:
    assert classify(method, endpoint, forge=forge).comment_author is checked


def test_a_github_item_is_read_as_the_issue_of_its_number_in_its_repository() -> None:
    request = classify("PATCH", f"{REPO}/pulls/7", forge="github")

    assert (request.project_path, request.item_endpoint) == ("example-owner/example-repo", f"{REPO}/issues/7")


def test_classify_reads_a_numeric_project_as_an_id() -> None:
    request = classify("POST", f"{PROJECT}/merge_requests/7/notes")

    assert (request.project_id, request.project_path) == (42, "")


def test_classify_decodes_an_encoded_project_path() -> None:
    request = classify("POST", f"{BY_PATH}/issues/8/notes")

    assert (request.project_id, request.project_path) == (None, PATH)


def test_classify_ignores_a_leading_slash_and_a_query_string() -> None:
    request = classify("PUT", f"/{PROJECT}/merge_requests/7/discussions/abc?resolved=true")

    assert request == WriteRequest(
        method="PUT",
        endpoint=f"{PROJECT}/merge_requests/7/discussions/abc",
        kind="resolve",
        item_kind="mr",
        item_iid=7,
        project_id=42,
        project_path="",
    )


def test_classify_names_a_non_project_endpoint_other_with_no_project() -> None:
    request = classify("POST", "user/status")

    assert (request.kind, request.project_id, request.project_path) == ("other", None, "")
