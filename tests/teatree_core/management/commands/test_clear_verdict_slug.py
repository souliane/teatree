"""The CLEAR's by-product verdict is keyed where the MERGE will look for it.

``resolve_pr_repo_slug`` is only half of the keystone's resolution; the other half is
the cross-repo reconcile. Issuance ran only the first half, so a CLEAR for a
downstream overlay's PR recorded its verdict under the running clone's ``origin`` while
the merge queried the recovered repo — a CLEAR unmergeable for its whole life, with
re-issuing reproducing the same wrong slug.
"""

from typing import cast
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.management.commands._clear_repository_scope import verdict_slug_of as _verdict_slug
from teatree.core.management.commands.ticket import ClearIssueResult
from teatree.core.merge.errors import MergePreconditionError
from teatree.core.models import ClearRequest, CriticDispatch, MergeClear, PullRequest, ReviewVerdict, Ticket
from tests._gitlab_merge_stub import RepoKeyedGitLabClient, patch_gitlab
from tests._merges_without_e2e import merging_without_e2e

_SHA = "b" * 40
_RECONCILE = "teatree.core.merge.pr_slug_resolution._reconcile_slug_against_reviewed_sha"
_REGISTRY = "teatree.core.merge.pr_slug_resolution._iter_candidate_repo_slugs"


def _request(slug: str) -> ClearRequest:
    return ClearRequest(
        pr_id=159,
        slug=slug,
        reviewed_sha=_SHA,
        reviewer_identity="cold-reviewer",
        gh_verify_result="green",
        blast_class="logic",
        host_kind="gitlab",
    )


class TestVerdictSlug:
    def test_a_registered_repo_clear_slug_never_probes_the_forge(self) -> None:
        with patch(_REGISTRY, return_value=["souliane/teatree"]), patch(_RECONCILE) as reconcile:
            assert _verdict_slug(_request("souliane/teatree"), "souliane/teatree") == "souliane/teatree"
        reconcile.assert_not_called()

    def test_a_workstream_slug_is_reconciled_to_the_repo_the_merge_binds(self) -> None:
        with (
            patch(_REGISTRY, return_value=["souliane/teatree"]),
            patch(_RECONCILE, return_value="d-org/o") as reconcile,
        ):
            resolved = _verdict_slug(_request("merge-candidate-working-repos"), "souliane/teatree")
        assert resolved == "d-org/o"
        assert reconcile.call_args.kwargs["initial_slug"] == "souliane/teatree"
        assert reconcile.call_args.kwargs["reviewed_sha"] == _SHA

    def test_a_head_branch_slug_the_shape_test_accepts_is_reconciled_too(self) -> None:
        # ``review-fixes/docs`` passes ``_looks_like_owner_repo``, so shape alone
        # skipped the reconcile and keyed the verdict into a namespace no repo-scoped
        # gate reads. The registry names no such repo, so it is reconciled like any
        # other non-repo slug.
        with patch(_REGISTRY, return_value=["souliane/teatree"]), patch(_RECONCILE, return_value="d-org/o") as rec:
            assert _verdict_slug(_request("review-fixes/docs"), "review-fixes/docs") == "d-org/o"
        assert rec.call_args.kwargs["initial_slug"] == "review-fixes/docs"

    def test_an_empty_registry_contradicts_nothing_so_the_shape_test_still_stands(self) -> None:
        with patch(_REGISTRY, return_value=[]), patch(_RECONCILE) as reconcile:
            assert _verdict_slug(_request("acme/unregistered"), "acme/unregistered") == "acme/unregistered"
        reconcile.assert_not_called()

    def test_a_refused_reconcile_keeps_the_initial_slug(self) -> None:
        # Issuance must never become STRICTER than the merge gate it feeds; the merge's
        # own SHA bind still refuses a genuinely moved head.
        with (
            patch(_REGISTRY, return_value=["souliane/teatree"]),
            patch(_RECONCILE, side_effect=MergePreconditionError("head moved")),
        ):
            assert _verdict_slug(_request("merge-candidate-working-repos"), "souliane/teatree") == "souliane/teatree"

    def test_a_genuine_bug_in_the_reconcile_is_never_swallowed(self) -> None:
        # The fail-open is scoped to forge unreachability; a programming error must
        # still surface rather than silently keying the verdict off a broken read.
        with (
            patch(_REGISTRY, return_value=["souliane/teatree"]),
            patch(_RECONCILE, side_effect=AttributeError("boom")),
            pytest.raises(AttributeError),
        ):
            _verdict_slug(_request("acme/unregistered"), "acme/unregistered")


_PR_ID = 159
_CLONE_ORIGIN = "souliane/teatree"
_RECOVERED = "downstream-org/downstream-overlay"
_STALE_SHA = "c" * 40
_WORKSTREAM_SLUG = "merge-candidate-working-repos"


def _forge_head_by_repo() -> RepoKeyedGitLabClient:
    """A forge whose MR #159 carries the reviewed SHA only in ``_RECOVERED``.

    The clone-origin repo exposes an unrelated same-numbered MR at ``_STALE_SHA``,
    which is the shape: the initially-resolved repo answers, just about the
    wrong MR.
    """
    return RepoKeyedGitLabClient({_RECOVERED: _SHA}, other_sha=_STALE_SHA)


class TestClearCommandReconcilesTheVerdictSlug(TestCase):
    """``ticket clear`` — not just the helper — keys the verdict where the merge reads it.

    ``_verdict_slug`` is only a fix if issuance calls it: dropping the one call site
    reverts whole, leaving the by-product verdict under the clone's ``origin``
    while the merge gate queries the recovered repo. So the binding is asserted end to
    end through ``call_command``, with only the GitLab HTTP client and the overlay-registry
    enumeration (both machine-dependent) stubbed.
    """

    def _issue_clear(self) -> ClearIssueResult:
        with (
            patch_gitlab(_forge_head_by_repo()),
            patch(
                "teatree.core.merge.pr_slug_resolution._iter_candidate_repo_slugs",
                return_value=[_CLONE_ORIGIN, _RECOVERED],
            ),
            patch(
                "teatree.core.management.commands.ticket.resolve_pr_repo_slug",
                return_value=_CLONE_ORIGIN,
            ),
        ):
            return cast(
                "ClearIssueResult",
                call_command(
                    "ticket",
                    "clear",
                    _PR_ID,
                    _WORKSTREAM_SLUG,
                    reviewed_sha=_SHA,
                    reviewer_identity="cold-reviewer",
                    forge="gitlab",
                    blast_class="docs",
                ),
            )

    def test_the_recorded_verdict_is_keyed_to_the_repo_the_merge_binds(self) -> None:
        result = self._issue_clear()

        assert result.get("issued") is True, result
        verdict = ReviewVerdict.objects.get(pr_id=_PR_ID)
        assert verdict.slug == _RECOVERED, (
            f"the CLEAR's by-product verdict must be keyed under the reconciled repo the merge "
            f"gate queries, not the initially-resolved {_CLONE_ORIGIN!r}; got {verdict.slug!r}"
        )

    def test_the_clear_row_keeps_the_workstream_slug_it_was_issued_with(self) -> None:
        # The reconcile targets the verdict key alone — the CLEAR itself still records
        # the workstream slug the orchestrator issued it under.
        self._issue_clear()

        assert MergeClear.objects.get(pr_id=_PR_ID).slug == _WORKSTREAM_SLUG

    def test_clear_pass_arms_the_merge_critic_before_merge(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")
        PullRequest.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            url=f"https://gitlab.com/{_RECOVERED}/-/merge_requests/{_PR_ID}",
            repo=_RECOVERED,
            iid=str(_PR_ID),
        )
        with (
            merging_without_e2e(),
            patch("teatree.core.gates.merge_critic_arm._reviewed_pr_is_current", return_value=True),
            self.captureOnCommitCallbacks(execute=True),
        ):
            result = self._issue_clear()

        assert result.get("issued") is True
        claim = CriticDispatch.objects.get(ticket=ticket, transition="merge", head_sha=_SHA)
        assert claim.task is not None
        assert claim.task.phase == "critic_reviewing"
