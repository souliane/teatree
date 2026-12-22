"""The URL parser and its public adapters agree on the repository, number and forge."""

import pytest

from teatree.url_classify import pr_ref, repo_and_iid
from teatree.utils.pr_ref import PrRef
from teatree.utils.url_slug import pr_ref_from_url


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://github.com/acme/ui/pull/42", PrRef("acme/ui", 42, "github")),
        ("https://github.com/acme/ui/pull/42/", PrRef("acme/ui", 42, "github")),
        ("https://gitlab.com/group/sub/api/-/merge_requests/42", PrRef("group/sub/api", 42, "gitlab")),
        ("https://gitlab.example.com/team/api/-/merge_requests/7", PrRef("team/api", 7, "gitlab")),
        ("https://gitlab.example.com/team/api/merge_requests/7", PrRef("team/api", 7, "gitlab")),
    ],
)
def test_parses_known_pr_mr_urls(url: str, expected: PrRef) -> None:
    assert pr_ref_from_url(url) == expected
    assert pr_ref(url) == expected
    assert repo_and_iid(url) == (expected.slug, expected.pr_id)


@pytest.mark.parametrize("url", ["https://github.com/acme/ui/issues/42", "https://github.com/acme/ui", "not-a-url", ""])
def test_returns_none_for_unrecognised_urls(url: str) -> None:
    assert pr_ref_from_url(url) is None
    assert pr_ref(url) is None
    assert repo_and_iid(url) is None
