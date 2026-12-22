"""Tri-state head-branch provenance read on GitLab.

``fetch_pr_same_repo`` is the §17.4.3 fork-gate input: True = same-repo head
(trusted), False = fork / cross-repo (holds for a human), None = the forge did
not report it ⇒ the gate fails closed to the author check. GitLab compares the
MR source/target project ids.
"""

import httpx

from teatree.backends.gitlab.merge_rpc import GitLabApiMergeRpc

_SLUG = "souliane/teatree"
_PR_ID = 42


class _StubClient:
    def __init__(self, body: object, *, failed: bool) -> None:
        self._body = body
        self._failed = failed

    def get_json(self, endpoint: str) -> object:
        if self._failed:
            raise _server_error(endpoint)
        return self._body


def _server_error(endpoint: str) -> httpx.HTTPStatusError:
    message = "500 Internal Server Error"
    return httpx.HTTPStatusError(
        message,
        request=httpx.Request("GET", f"https://gitlab.example/{endpoint}"),
        response=httpx.Response(httpx.codes.INTERNAL_SERVER_ERROR),
    )


def _glab(body: object, *, failed: bool = False) -> GitLabApiMergeRpc:
    return GitLabApiMergeRpc(_StubClient(body, failed=failed))


class TestGitLabProvenance:
    def test_same_project_ids_is_same_repo(self) -> None:
        rpc = _glab({"source_project_id": 7, "target_project_id": 7})
        assert rpc.fetch_pr_same_repo(slug=_SLUG, pr_id=_PR_ID) is True

    def test_distinct_project_ids_is_fork(self) -> None:
        rpc = _glab({"source_project_id": 9, "target_project_id": 7})
        assert rpc.fetch_pr_same_repo(slug=_SLUG, pr_id=_PR_ID) is False

    def test_missing_project_ids_is_unknown(self) -> None:
        rpc = _glab({"iid": 42})
        assert rpc.fetch_pr_same_repo(slug=_SLUG, pr_id=_PR_ID) is None

    def test_forge_error_is_unknown(self) -> None:
        rpc = _glab({}, failed=True)
        assert rpc.fetch_pr_same_repo(slug=_SLUG, pr_id=_PR_ID) is None
