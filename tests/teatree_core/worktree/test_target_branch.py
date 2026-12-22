"""Which branch a shipped PR targets, and which ref the currency gates predict against.

The ticket names a stacked target per repository; with none named the forge default stands. These tests pin both
spellings: the bare name the forge API needs, and the remote-qualified ref the merge-prediction gates need.
"""

from unittest.mock import patch

from django.test import TestCase

from teatree.core.models import ConfigSetting, Ticket
from teatree.core.worktree.target_branch import (
    bare_target,
    qualified_target,
    resolve_pr_target_branch,
    resolve_target_branch,
)

_RETIRED_STORED_TARGET = "chore/long-lived-integration"
_DEFAULT_BRANCH = "teatree.utils.git_default_branch.default_branch"


class TestQualification(TestCase):
    def test_a_prefixed_branch_name_is_not_remote_qualified(self) -> None:
        assert qualified_target("release/1.2") == "origin/release/1.2"

    def test_an_already_remote_ref_is_left_alone(self) -> None:
        assert qualified_target("origin/main") == "origin/main"
        assert qualified_target("upstream/main") == "upstream/main"

    def test_bare_strips_only_the_remote_prefix(self) -> None:
        assert bare_target("origin/release/1.2") == "release/1.2"
        assert bare_target("  release/1.2  ") == "release/1.2"


class TestResolvePrTargetBranch(TestCase):
    """The bare branch a ``PullRequestSpec`` targets — ``""`` defers to the forge default."""

    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(overlay="t3-teatree", extra={})

    def test_a_ticket_naming_nothing_defers_to_the_forge_default(self) -> None:
        assert resolve_pr_target_branch(self.ticket, repo_slug="acme/repo-a") == ""

    def test_an_orphan_branch_with_no_ticket_defers_to_the_forge_default(self) -> None:
        assert resolve_pr_target_branch(None, repo_slug="acme/repo-a") == ""

    def test_a_stored_row_of_the_retired_setting_changes_nothing(self) -> None:
        ConfigSetting.objects.set_value("target_branch", _RETIRED_STORED_TARGET)
        assert resolve_pr_target_branch(self.ticket, repo_slug="acme/repo-a") == ""

    def test_ticket_override_is_the_pr_target(self) -> None:
        self.ticket.extra = {"target_branch": {"acme/repo-a": "release/1.2"}}
        assert resolve_pr_target_branch(self.ticket, repo_slug="acme/repo-a") == "release/1.2"

    def test_ticket_override_does_not_leak_to_a_sibling_repo(self) -> None:
        self.ticket.extra = {"target_branch": {"acme/repo-a": "release/1.2"}}

        assert resolve_pr_target_branch(self.ticket, repo_slug="acme/repo-b") == ""

    def test_legacy_scalar_ticket_override_applies_to_every_repo(self) -> None:
        self.ticket.extra = {"target_branch": "origin/release/legacy-stack"}

        assert resolve_pr_target_branch(self.ticket, repo_slug="acme/repo-a") == "release/legacy-stack"
        assert resolve_pr_target_branch(self.ticket, repo_slug="acme/repo-b") == "release/legacy-stack"


class TestResolveTargetBranch(TestCase):
    """The remote-qualified ref the merge-prediction gates fetch and compare against."""

    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(overlay="t3-teatree", extra={})

    def test_a_ticket_naming_nothing_keeps_the_repo_default(self) -> None:
        with patch(_DEFAULT_BRANCH, return_value="main"):
            assert resolve_target_branch(self.ticket, "/repo") == "origin/main"

    def test_a_stored_row_of_the_retired_setting_changes_nothing(self) -> None:
        ConfigSetting.objects.set_value("target_branch", _RETIRED_STORED_TARGET)
        with patch(_DEFAULT_BRANCH, return_value="main"):
            assert resolve_target_branch(self.ticket, "/repo") == "origin/main"

    def test_a_prefixed_ticket_override_is_remote_qualified(self) -> None:
        # ``release/1.2`` returned bare would make ``git fetch release`` the
        # fetch step — it fails, and the gate then fails OPEN with no probe.
        self.ticket.extra = {"target_branch": {"acme/repo-a": "release/1.2"}}
        with (
            patch(_DEFAULT_BRANCH, return_value="main"),
            patch("teatree.core.worktree.target_branch.git.remote_slug", return_value="acme/repo-a"),
        ):
            assert resolve_target_branch(self.ticket, "/repo") == "origin/release/1.2"

    def test_a_ticket_override_for_another_repo_falls_back_to_this_repos_default(self) -> None:
        self.ticket.extra = {"target_branch": {"acme/repo-a": "release/1.2"}}
        with (
            patch(_DEFAULT_BRANCH, return_value="main"),
            patch("teatree.core.worktree.target_branch.git.remote_slug", return_value="acme/repo-b"),
        ):
            assert resolve_target_branch(self.ticket, "/repo-b") == "origin/main"

    def test_legacy_scalar_ticket_override_is_remote_qualified(self) -> None:
        self.ticket.extra = {"target_branch": "release/legacy-stack"}
        with patch("teatree.core.worktree.target_branch.git.remote_slug", return_value="acme/repo-a"):
            assert resolve_target_branch(self.ticket, "/repo") == "origin/release/legacy-stack"

    def test_an_unresolvable_repo_default_falls_back_to_origin_main(self) -> None:
        with patch(_DEFAULT_BRANCH, side_effect=RuntimeError("not a git repo")):
            assert resolve_target_branch(self.ticket, "/repo") == "origin/main"
