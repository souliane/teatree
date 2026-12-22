"""Tests for the sweep's stale-base merge-update remedy.

Covers the classification predicate (:func:`red_required_at_stale_base`) and the
GitLab client's refusal to update a branch without a SHA bind. The scanner-level
decision ladder and the three bounds are pinned in ``test_pr_sweep_scanner.py``.
"""

from unittest.mock import patch

from teatree.loop.scanners.pr_sweep_decision import red_required_at_stale_base
from teatree.loop.scanners.pr_sweep_gitlab import GlabPrApiClient

SLUG = "souliane/teatree"
HEAD = "feedfacecafebabe1234567890abcdef12345678"


class TestRedRequiredAtStaleBase:
    """The rule: a required red is UNKNOWN when the base it judged has moved."""

    def test_red_on_behind_branch_is_stale(self) -> None:
        assert red_required_at_stale_base({"test (3.13)"}, behind_main=True, conflicted=False) is True

    def test_repo_state_red_on_behind_branch_is_stale(self) -> None:
        assert red_required_at_stale_base({"blueprint-cross-pr"}, behind_main=True, conflicted=False) is True

    def test_red_on_up_to_date_branch_is_the_branchs_own_verdict(self) -> None:
        assert red_required_at_stale_base({"test (3.13)"}, behind_main=False, conflicted=False) is False

    def test_no_failing_required_check_is_never_stale(self) -> None:
        assert red_required_at_stale_base(set(), behind_main=True, conflicted=False) is False

    def test_conflicted_branch_needs_resolution_not_a_merge_update(self) -> None:
        # A conflict is also behind, and truthfully reported so — this is what refuses it.
        assert red_required_at_stale_base({"test (3.13)"}, behind_main=True, conflicted=True) is False


class TestGitlabUpdatePrBranch:
    def test_gitlab_has_no_sha_bound_update_so_it_never_updates_and_reads_nothing(self) -> None:
        with patch.object(GlabPrApiClient, "_backend") as backend:
            updated = GlabPrApiClient().update_pr_branch(slug=SLUG, pr_id=4029, expected_head_oid=HEAD)

        assert updated is False
        backend.assert_not_called()
