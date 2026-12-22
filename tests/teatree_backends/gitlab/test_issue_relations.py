"""What GitLab says names an issue: a merge request that closes it is told apart from one that only mentions it."""

from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest

from teatree.backends.gitlab.issue_relations import compare_branch, related_merge_requests

ISSUE = "https://gitlab.com/team/client/-/issues/8"


class _Api:
    """GitLab's answers for one issue's related and closing merge requests."""

    def __init__(self, related: list[dict[str, object]], closing: list[dict[str, object]]) -> None:
        self.pages = {"related_merge_requests": related, "closed_by": closing}

    @staticmethod
    def resolve_project(path: str) -> SimpleNamespace:
        return SimpleNamespace(project_id=4, path_with_namespace=path, default_branch="main")

    def get_json_paginated(self, endpoint: str, *, require_list: bool = False) -> list[dict[str, object]]:
        return next(rows for key, rows in self.pages.items() if f"/{key}?" in endpoint)


def _request(number: int, state: str) -> dict[str, object]:
    return {
        "web_url": f"https://gitlab.com/team/product/-/merge_requests/{number}",
        "title": "Fix the form",
        "state": state,
        "target_branch": "main",
        "author": {"username": "colleague"},
        "references": {"full": f"team/product!{number}"},
    }


def test_a_merge_request_that_closes_the_issue_is_marked_and_a_mention_is_not() -> None:
    api = _Api(related=[_request(1, "merged"), _request(2, "merged")], closing=[_request(2, "merged")])

    found = {row["url"].rsplit("/", 1)[-1]: row for row in related_merge_requests(api, ISSUE)}

    assert (found["1"]["closes"], found["2"]["closes"]) == (False, True)
    assert found["2"]["repo"] == "team/product"


_BRANCH = "work/8"
_COMPARE = "projects/4/repository/compare?from=main&to=work%2F8"
_BASE = "projects/4/repository/branches/main"
_FEATURE = "projects/4/repository/branches/work%2F8"


def _forge(replies: dict[str, object]) -> MagicMock:
    def get_json(endpoint: str) -> object:
        result = replies[endpoint]
        if isinstance(result, int):
            httpx.Response(result, request=httpx.Request("GET", f"https://forge.example/{endpoint}")).raise_for_status()
        return result

    api = MagicMock()
    api.resolve_project.return_value = _Api.resolve_project("team/client")
    api.get_json.side_effect = get_json
    return api


@pytest.mark.parametrize(("default", "feature"), [({"name": "main"}, {"name": _BRANCH}), (404, 404)])
def test_an_unavailable_comparison_does_not_prove_a_ticket_branch_absent(default: object, feature: object) -> None:
    api = _forge({_COMPARE: 404, _BASE: default, _FEATURE: feature})
    with pytest.raises(httpx.HTTPStatusError):
        compare_branch(api, repo="team/client", branch=_BRANCH)


def test_absence_is_confirmed_against_the_same_projects_known_branch() -> None:
    api = _forge({_COMPARE: 404, _BASE: {"name": "main"}, _FEATURE: 404})
    result = compare_branch(api, repo="team/client", branch=_BRANCH)
    assert result == {"exists": False, "default_branch": "main", "ahead": []}
    assert {call.args[0] for call in api.get_json.call_args_list} == {_COMPARE, _BASE, _FEATURE}


@pytest.mark.parametrize("invalid", [None, {}, {"title": ["Fix"], "committed_date": "2026-01-02"}])
def test_unreadable_commit_evidence_is_reported_instead_of_counted(invalid: object) -> None:
    api = _forge({_COMPARE: {"commits": [invalid]}})
    with pytest.raises(TypeError, match="invalid branch comparison"):
        compare_branch(api, repo="team/client", branch=_BRANCH)
