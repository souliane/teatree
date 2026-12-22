"""The reaction judge's GitLab forge reader: GitLab merge requests only, with the overlay's token."""

import pytest
from django.apps import apps

from teatree.backends.gitlab import approval_at_head
from teatree.core.publishing.forge_head import ForgeHeadUnreadableError, read_forge_head

MR = "https://gitlab.example.com/team/project/-/merge_requests/7"


def test_a_url_that_is_no_gitlab_merge_request_is_unreadable() -> None:
    with pytest.raises(ForgeHeadUnreadableError, match="not a GitLab merge request"):
        approval_at_head.forge_head_for_url("https://github.com/team/project/pull/7")


def test_a_merge_request_with_no_token_is_unreadable() -> None:
    with pytest.raises(ForgeHeadUnreadableError, match="gitlab_token_pass_key"):
        approval_at_head.forge_head_for_url(MR)


def test_the_backends_app_installs_this_reader_for_gitlab_merge_requests() -> None:
    apps.get_app_config("backends").ready()

    with pytest.raises(ForgeHeadUnreadableError, match="gitlab_token_pass_key"):
        read_forge_head(MR)
