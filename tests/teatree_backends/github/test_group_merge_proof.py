"""Follow the closed head across GitHub pages before deciding whether another pull request delivered it."""

import pytest

from teatree.backends.github import GitHubCodeHost
from tests._github_api_fake import TOKEN, FakeGitHub

SLUG = "team/project"
HEAD = "a" * 40
MERGE_SHA = "b" * 40
CONTAINING = f"/repos/{SLUG}/commits/{HEAD}/pulls"
NEXT = f"{CONTAINING}?page=2"
GROUP = {
    "number": 43,
    "merged_at": "2026-01-03T00:00:00Z",
    "base": {"ref": "main"},
    "merge_commit_sha": MERGE_SHA,
    "html_url": f"https://github.com/{SLUG}/pull/43",
}


def _forge(first: object, second: object, *, status: int = 200) -> FakeGitHub:
    fake = FakeGitHub()
    fake.answer("GET", f"/repos/{SLUG}/pulls/7", {"head": {"sha": HEAD}, "base": {"ref": "main"}})
    for endpoint in (CONTAINING, f"{CONTAINING}?per_page=100"):
        fake.answer("GET", endpoint, first, headers={"link": f'<https://api.github.com{NEXT}>; rel="next"'})
    fake.answer("GET", NEXT, second, status=status)
    return fake


def test_a_group_merge_on_a_later_page_proves_delivery_to_the_same_branch() -> None:
    fake = _forge(
        [{**GROUP, "number": 7}, {**GROUP, "base": {"ref": "other"}}, {**GROUP, "merged_at": None}],
        [GROUP],
    )
    with fake.serving():
        result = GitHubCodeHost(token=TOKEN).fetch_pr_carriers(slug=SLUG, pr_id=7)
    assert not result.unreadable
    assert [(item.url, item.merged_sha) for item in result.carriers] == [(GROUP["html_url"], MERGE_SHA)]
    assert fake.targets[-1].endswith(NEXT)


@pytest.mark.parametrize(
    ("page", "status"), [({"message": "unavailable"}, 503), ({"not": "a list"}, 200), ([None], 200)]
)
def test_an_incomplete_read_can_never_prove_the_head_has_no_merged_carrier(page: object, status: int) -> None:
    fake = _forge([], page, status=status)
    with fake.serving():
        result = GitHubCodeHost(token=TOKEN).fetch_pr_carriers(slug=SLUG, pr_id=7)
    assert result.first is None
    assert HEAD in result.unreadable


def test_a_merged_request_missing_its_merge_commit_is_unchecked() -> None:
    fake = _forge([{**GROUP, "merge_commit_sha": None}], [])
    with fake.serving():
        result = GitHubCodeHost(token=TOKEN).fetch_pr_carriers(slug=SLUG, pr_id=7)
    assert result.first is None
    assert HEAD in result.unreadable
