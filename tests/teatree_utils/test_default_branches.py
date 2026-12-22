"""The one rule on pushing to a default branch, as a pure decision over the branch and the remote's listed default."""

import pytest

from teatree.utils.default_branches import PROTECTED_BRANCHES, default_branch_refusal, is_default_branch


@pytest.mark.parametrize("name", sorted(PROTECTED_BRANCHES))
@pytest.mark.parametrize("spelling", ["{}", "refs/heads/{}"])
def test_every_guarded_name_is_refused_whatever_the_remote_lists(name: str, spelling: str) -> None:
    assert "is a default branch" in default_branch_refusal(spelling.format(name), remote_default="")


@pytest.mark.parametrize("remote_default", ["production", "refs/heads/production"])
def test_the_remotes_own_default_is_refused_by_any_name(remote_default: str) -> None:
    assert is_default_branch("refs/heads/production", remote_default=remote_default)
    assert "'production' is a default branch" in default_branch_refusal("production", remote_default=remote_default)


def test_a_feature_branch_is_not_refused_when_the_remote_lists_another_default_or_none() -> None:
    assert default_branch_refusal("factory/7-x", remote_default="refs/heads/main") == ""
    assert default_branch_refusal("factory/7-x", remote_default="") == ""


def test_a_default_that_could_not_be_read_refuses_closed() -> None:
    assert "(fail closed)" in default_branch_refusal("factory/7-x", remote_default=None)


def test_an_empty_listed_default_never_matches_an_empty_name() -> None:
    assert not is_default_branch("", remote_default="")
