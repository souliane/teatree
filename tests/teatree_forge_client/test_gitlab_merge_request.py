import base64
import datetime as dt
from collections.abc import Callable
from unittest.mock import Mock

import httpx
import pytest

from teatree.forge_client.gitlab_merge_request import (
    GATE_NOTE_MARKER,
    GitLabMergeRequest,
    MergeRequestUnreadableError,
    reviewer_note_times,
    unanswered_threads,
    unresolved_threads,
)
from teatree.forge_credentials import ForgeTokenResolution, ForgeTokenState
from teatree.types import RawAPIDict
from tests._outbound_wire import OTHER_HOST_URL, URL_NOT_ON_THE_FORGE, redirecting_the_forge_to, tap_wire

_MR = "https://gitlab.com/example-group/example-client/-/merge_requests/47"
_PROJECT = "https://gitlab.com/api/v4/projects/example-group%2Fexample-client"
_FAKE_CREDENTIAL = "not-a-real-credential"

_ANSWERS = {
    _PROJECT: {"merge_trains_enabled": False},
    f"{_PROJECT}/merge_requests/47": {"sha": "abc"},
    f"{_PROJECT}/merge_requests/47/approvals": {"approvals_left": 0},
    f"{_PROJECT}/merge_requests/47/versions?per_page=100&page=1": [
        {"head_commit_sha": "abc", "created_at": "2026-10-05T09:00:00.000+02:00"},
        {"head_commit_sha": "old", "created_at": "2026-10-04T09:00:00.000+02:00"},
    ],
    f"{_PROJECT}/merge_requests/47/discussions?per_page=100&page=1": [{"notes": []}],
    f"{_PROJECT}/merge_requests/47/diffs?per_page=100&page=1": [{"new_path": "e2e/a.spec.ts", "deleted_file": False}],
    f"{_PROJECT}/merge_requests/47/pipelines?per_page=20&page=1": {"message": "500 Internal Server Error"},
    f"{_PROJECT}/merge_requests/47/commits?per_page=100&page=1": ["not a commit"],
}


@pytest.fixture
def gitlab(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    resolution = ForgeTokenResolution(
        credential="gitlab_token", overlay_name="t3-teatree", state=ForgeTokenState.TOKEN, token=_FAKE_CREDENTIAL
    )
    monkeypatch.setattr("teatree.forge_client.gitlab_merge_request.resolve_url_token", lambda *_, **__: resolution)
    asked: list[str] = []

    def get(url: str, *, headers: dict[str, str], **_: object) -> httpx.Response:
        asked.append(url)
        assert headers["PRIVATE-TOKEN"] == _FAKE_CREDENTIAL
        return httpx.Response(200, json=_ANSWERS[url], request=httpx.Request("GET", url))

    monkeypatch.setattr("teatree.utils.forge_http.ForgeSession.get", staticmethod(get))
    return asked


def test_each_read_asks_its_own_endpoint_with_the_url_token(gitlab: list[str]) -> None:
    merge_request = GitLabMergeRequest.for_url(_MR)

    assert merge_request.token == _FAKE_CREDENTIAL
    assert merge_request.project_settings() == {"merge_trains_enabled": False}
    assert merge_request.detail() == {"sha": "abc"}
    assert merge_request.approvals() == {"approvals_left": 0}
    assert merge_request.discussions() == [{"notes": []}]
    assert merge_request.head_pushed_at("abc") == dt.datetime(2026, 10, 5, 7, 0, tzinfo=dt.UTC)
    assert len(gitlab) == 5


def test_the_changes_are_the_merge_request_s_own_paginated_diffs(gitlab: list[str]) -> None:
    assert GitLabMergeRequest.for_url(_MR).changes() == [{"new_path": "e2e/a.spec.ts", "deleted_file": False}]
    assert gitlab == [f"{_PROJECT}/merge_requests/47/diffs?per_page=100&page=1"]


@pytest.mark.parametrize(
    "read",
    [lambda merge_request: merge_request.pipelines(), lambda merge_request: merge_request.commits()],
    ids=["a pipeline list that is not a list", "a commit list whose entries are not objects"],
)
def test_a_malformed_pipeline_or_commit_reply_is_unreadable_never_an_empty_list(
    gitlab: list[str], read: Callable[[GitLabMergeRequest], object]
) -> None:
    with pytest.raises(MergeRequestUnreadableError):
        read(GitLabMergeRequest.for_url(_MR))


def test_a_comparison_asks_the_compare_endpoint_from_the_base_to_the_head(
    gitlab: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    compare = f"{_PROJECT}/repository/compare?from=base1234&to=head5678"
    monkeypatch.setitem(_ANSWERS, compare, {"commits": [], "diffs": []})

    assert GitLabMergeRequest.for_url(_MR).compare("base1234", "head5678") == {"commits": [], "diffs": []}
    assert gitlab == [compare]


@pytest.mark.usefixtures("gitlab")
def test_a_file_reads_as_its_text_and_as_empty_when_the_ref_lacks_it_but_any_other_forge_error_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    content = base64.b64encode(b"def test_a():\n    assert 1\n").decode()

    def get(url: str, **_: object) -> httpx.Response:
        status = {"present.py": 200, "missing.py": 404}.get(url.rsplit("%2F", 1)[-1].split("?")[0], 500)
        return httpx.Response(status, json={"content": content}, request=httpx.Request("GET", url))

    monkeypatch.setattr("teatree.utils.forge_http.ForgeSession.get", staticmethod(get))
    merge_request = GitLabMergeRequest.for_url(_MR)

    assert merge_request.file_text("tests/present.py", "abc") == "def test_a():\n    assert 1\n"
    assert merge_request.file_text("tests/missing.py", "abc") == ""
    with pytest.raises(httpx.HTTPStatusError):
        merge_request.file_text("tests/broken.py", "abc")


@pytest.mark.usefixtures("gitlab")
def test_a_train_car_reads_as_none_off_the_train_but_any_other_forge_error_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    statuses = {"47": 200, "48": 404}

    def get(url: str, **_: object) -> httpx.Response:
        iid = url.rsplit("/", 1)[-1]
        return httpx.Response(statuses.get(iid, 500), json={"status": "fresh"}, request=httpx.Request("GET", url))

    monkeypatch.setattr("teatree.utils.forge_http.ForgeSession.get", staticmethod(get))

    assert GitLabMergeRequest.for_url(_MR).train_car() == {"status": "fresh"}
    assert GitLabMergeRequest.for_url(_MR.replace("47", "48")).train_car() is None
    with pytest.raises(httpx.HTTPStatusError):
        GitLabMergeRequest.for_url(_MR.replace("47", "49")).train_car()


def test_the_merge_request_pipelines_are_read_from_its_own_list(
    gitlab: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    listed = f"{_PROJECT}/merge_requests/47/pipelines?per_page=20&page=1"
    monkeypatch.setitem(_ANSWERS, listed, [{"ref": "refs/merge-requests/47/train", "status": "failed"}])

    assert GitLabMergeRequest.for_url(_MR).pipelines() == [{"ref": "refs/merge-requests/47/train", "status": "failed"}]
    assert gitlab == [listed]


@pytest.mark.usefixtures("gitlab")
def test_a_re_pushed_head_is_dated_by_its_latest_push(monkeypatch: pytest.MonkeyPatch) -> None:
    pushes = [
        {"head_commit_sha": "abc", "created_at": "2026-10-05T12:00:00Z"},
        {"head_commit_sha": "other", "created_at": "2026-10-05T10:00:00Z"},
        {"head_commit_sha": "abc", "created_at": "2026-10-05T08:00:00Z"},
    ]
    monkeypatch.setitem(_ANSWERS, f"{_PROJECT}/merge_requests/47/versions?per_page=100&page=1", pushes)

    assert GitLabMergeRequest.for_url(_MR).head_pushed_at("abc") == dt.datetime(2026, 10, 5, 12, 0, tzinfo=dt.UTC)


def test_a_head_no_version_records_is_unreadable(gitlab: list[str]) -> None:
    with pytest.raises(MergeRequestUnreadableError):
        GitLabMergeRequest.for_url(_MR).head_pushed_at("never-pushed")


def test_a_url_without_a_token_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    resolution = ForgeTokenResolution(credential="gitlab_token", overlay_name="t3-teatree", state=ForgeTokenState.UNSET)
    monkeypatch.setattr("teatree.forge_client.gitlab_merge_request.resolve_url_token", lambda *_, **__: resolution)

    with pytest.raises(MergeRequestUnreadableError):
        GitLabMergeRequest.for_url(_MR)


@pytest.fixture
def resolve_token(monkeypatch: pytest.MonkeyPatch) -> Mock:
    resolution = ForgeTokenResolution(
        credential="gitlab_token", overlay_name="t3-teatree", state=ForgeTokenState.TOKEN, token=_FAKE_CREDENTIAL
    )
    resolver = Mock(return_value=resolution)
    monkeypatch.setattr("teatree.forge_client.gitlab_merge_request.resolve_url_token", resolver)
    return resolver


def test_a_url_not_on_the_forge_is_unreadable_with_no_token_and_no_request(
    resolve_token: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    wire = tap_wire(monkeypatch)

    with pytest.raises(MergeRequestUnreadableError):
        GitLabMergeRequest.for_url(URL_NOT_ON_THE_FORGE).detail()

    resolve_token.assert_not_called()
    assert wire == []


@pytest.mark.usefixtures("resolve_token")
def test_a_redirect_from_the_forge_to_another_host_is_never_followed(monkeypatch: pytest.MonkeyPatch) -> None:
    wire = tap_wire(monkeypatch, redirecting_the_forge_to(OTHER_HOST_URL))

    with pytest.raises(httpx.HTTPStatusError):
        GitLabMergeRequest.for_url(_MR).detail()

    assert [request.url.host for request in wire] == ["gitlab.com"]


_COLLEAGUE_NOTE = {
    "author": {"username": "a-colleague"},
    "created_at": "2026-10-05T10:00:00+02:00",
    "system": False,
    "resolvable": True,
    "resolved": False,
    "body": "please rename this",
}
_OWNER = ("owner",)


@pytest.mark.parametrize(
    "count",
    [
        unresolved_threads,
        lambda discussions: unanswered_threads(discussions, ours=_OWNER),
        lambda discussions: len(reviewer_note_times(discussions, ours=_OWNER)),
    ],
    ids=["unresolved_threads", "unanswered_threads", "reviewer_note_times"],
)
def test_the_merge_gate_note_counts_as_no_thread_and_no_review_activity(
    count: Callable[[list[RawAPIDict]], int],
) -> None:
    marked = {**_COLLEAGUE_NOTE, "body": f"{GATE_NOTE_MARKER}\nMerge gates at `c0ffee12`"}

    assert count([{"notes": [_COLLEAGUE_NOTE]}]) == 1
    assert count([{"notes": [marked]}]) == 0


@pytest.mark.parametrize("page", [{"message": "retry"}, [{"id": "thread"}], [{"notes": [None]}]])
@pytest.mark.usefixtures("gitlab")
def test_an_incomplete_discussion_page_cannot_clear_the_review_threads(
    monkeypatch: pytest.MonkeyPatch, page: object
) -> None:
    monkeypatch.setitem(_ANSWERS, f"{_PROJECT}/merge_requests/47/discussions?per_page=100&page=1", page)

    with pytest.raises(MergeRequestUnreadableError):
        GitLabMergeRequest.for_url(_MR).discussions()
