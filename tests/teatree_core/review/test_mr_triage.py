"""The MR-triage ladder: one rung fires per MR, and no MR ever falls through silently.

Every case here is pure — :func:`triage` takes facts and returns a verdict, so
these assertions pin the DECISION, never a forge/Slack round-trip.

Repo names and branch names are SYNTHETIC.
"""

import datetime as dt
from dataclasses import replace
from typing import Any

import pytest

from teatree.core.review.mr_triage import (
    HEDGED_REVIEW_REQUEST_NOTE,
    CiState,
    MrFacts,
    RepoOwner,
    ReviewRequestState,
    TriageAction,
    TriageReason,
    triage,
)

_DAY = dt.timedelta(days=1)

_REVIEWED = MrFacts(
    ci=CiState.GREEN,
    review_request=ReviewRequestState.REQUESTED,
    idle_since_review_requested=3 * _DAY,
)

_UNREVIEWED = MrFacts(
    ci=CiState.GREEN,
    review_request=ReviewRequestState.NONE,
)


def _reviewed(**overrides: Any) -> MrFacts:
    """An open, green, review-requested, unapproved MR — the step-6 baseline."""
    return replace(_REVIEWED, **overrides)


def _unreviewed(**overrides: Any) -> MrFacts:
    """An open, green MR nobody has been asked to review yet — the step-5 baseline."""
    return replace(_UNREVIEWED, **overrides)


class TestDraftLeavesTriageBelowRedCi:
    def test_a_green_draft_produces_no_action(self) -> None:
        verdict = triage(_unreviewed(draft=True))

        assert verdict.action is TriageAction.NONE
        assert verdict.reason is TriageReason.DRAFT

    def test_a_bare_draft_produces_no_action(self) -> None:
        assert triage(MrFacts(draft=True)).reason is TriageReason.DRAFT

    def test_a_red_draft_still_owes_the_ci_fix(self) -> None:
        """THE ordering control: EVERY merge request owes green CI, a draft included.

        Were the draft rung placed ABOVE failed-CI, this fact set would report
        NONE and a broken draft would sit red in silence until someone opened it.
        """
        red_draft = _unreviewed(draft=True, ci=CiState.FAILED)

        verdict = triage(red_draft)

        assert verdict.action is TriageAction.FIX_CI
        assert verdict.reason is TriageReason.CI_FAILED

    def test_a_draft_wins_over_every_rung_below_it(self) -> None:
        loud = _unreviewed(
            draft=True,
            target_branch="feature/base",
            repo_default_branch="main",
            base_review_request=ReviewRequestState.NONE,
        )

        assert triage(loud).action is TriageAction.NONE


class TestFailedCiIsTheFirstRung:
    def test_failed_ci_asks_for_a_fix(self) -> None:
        verdict = triage(_unreviewed(ci=CiState.FAILED))

        assert verdict.action is TriageAction.FIX_CI
        assert verdict.reason is TriageReason.CI_FAILED

    def test_unreadable_ci_is_never_reported_as_failed(self) -> None:
        """UNKNOWN means "we could not read it", not "it is red" — no fix dispatch."""
        assert triage(_unreviewed(ci=CiState.UNKNOWN)).action is not TriageAction.FIX_CI


class TestFactoryReviewedRepo:
    def test_a_factory_reviewed_merge_request_needs_no_action(self) -> None:
        verdict = triage(_unreviewed(by_factory=True))

        assert verdict.action is TriageAction.NONE
        assert verdict.reason is TriageReason.FACTORY_REVIEWED

    def test_red_ci_outranks_the_factorys_own_review(self) -> None:
        """THE ordering control: a factory-reviewed repo owes no review request but still owes CI.

        Were the factory-reviewed rung placed ABOVE the failed-CI rung, this fact set would
        report NONE and a red factory-reviewed merge request would sit broken in silence.
        """
        red_and_factory_reviewed = _unreviewed(by_factory=True, ci=CiState.FAILED)

        verdict = triage(red_and_factory_reviewed)

        assert verdict.action is TriageAction.FIX_CI
        assert verdict.reason is TriageReason.CI_FAILED

    def test_the_factorys_own_review_outranks_every_social_rung(self) -> None:
        social = _unreviewed(
            by_factory=True,
            repo_fit_tripwire="content belongs in another repo",
            work_group="tenant-onboarding",
            work_group_unready_members=2,
            target_branch="feature/base",
            repo_default_branch="main",
            base_review_request=ReviewRequestState.NONE,
        )

        assert triage(social).reason is TriageReason.FACTORY_REVIEWED

    def test_a_draft_still_leaves_triage_before_the_factory_reviewed_rung_speaks(self) -> None:
        assert triage(_unreviewed(by_factory=True, draft=True)).reason is TriageReason.DRAFT

    def test_a_repo_not_reviewed_by_the_factory_is_unaffected(self) -> None:
        assert MrFacts().by_factory is False
        assert triage(_unreviewed()).action is TriageAction.REQUEST_REVIEW


class TestStackedOnAnUnreviewedBase:
    def test_non_default_target_with_unrequested_base_is_flagged(self) -> None:
        verdict = triage(
            _unreviewed(
                target_branch="feature/base",
                repo_default_branch="main",
                base_review_request=ReviewRequestState.NONE,
            )
        )

        assert verdict.action is TriageAction.FLAG_STACKED_ON_UNREVIEWED_BASE
        assert verdict.reason is TriageReason.STACKED_ON_UNREVIEWED_BASE

    def test_non_default_target_with_a_reviewed_base_is_not_flagged(self) -> None:
        deliberate_chain = _unreviewed(
            target_branch="feature/base",
            repo_default_branch="main",
            base_review_request=ReviewRequestState.REQUESTED,
        )

        assert triage(deliberate_chain).action is not TriageAction.FLAG_STACKED_ON_UNREVIEWED_BASE

    def test_unknown_base_state_is_not_flagged(self) -> None:
        """Only a determinate "the base was never sent for review" is the smell."""
        unknown_base = _unreviewed(target_branch="feature/base", repo_default_branch="main")

        assert triage(unknown_base).action is not TriageAction.FLAG_STACKED_ON_UNREVIEWED_BASE

    def test_default_target_is_never_flagged(self) -> None:
        on_default = _unreviewed(
            target_branch="main",
            repo_default_branch="main",
            base_review_request=ReviewRequestState.NONE,
        )

        assert triage(on_default).action is not TriageAction.FLAG_STACKED_ON_UNREVIEWED_BASE


class TestRepoFitEscalation:
    def test_repo_fit_tripwire_escalates(self) -> None:
        verdict = triage(_unreviewed(repo_fit_tripwire="content belongs in another repo"))

        assert verdict.action is TriageAction.ESCALATE_MODEL
        assert verdict.reason is TriageReason.REPO_FIT
        assert verdict.detail == "content belongs in another repo"


class TestWorkGroupHold:
    def test_an_unready_sibling_holds_the_whole_group(self) -> None:
        verdict = triage(_unreviewed(work_group="tenant-onboarding", work_group_unready_members=1))

        assert verdict.action is TriageAction.WAIT
        assert verdict.reason is TriageReason.WORK_GROUP_NOT_READY
        assert verdict.detail == "tenant-onboarding"

    def test_a_group_whose_siblings_are_all_ready_is_released(self) -> None:
        ready = _unreviewed(work_group="tenant-onboarding", work_group_unready_members=0)

        assert triage(ready).action is TriageAction.REQUEST_REVIEW

    def test_an_unready_count_without_a_group_holds_nothing(self) -> None:
        assert triage(_unreviewed(work_group_unready_members=3)).action is TriageAction.REQUEST_REVIEW

    def test_the_hold_outranks_the_review_request(self) -> None:
        """A per-merge-request review would judge a fragment of the unit of work."""
        held = _unreviewed(work_group="tenant-onboarding", work_group_unready_members=2, author_unsure=True)

        assert triage(held).reason is TriageReason.WORK_GROUP_NOT_READY


class TestNoReviewRequestYet:
    def test_green_and_fresh_requests_review(self) -> None:
        verdict = triage(_unreviewed())

        assert verdict.action is TriageAction.REQUEST_REVIEW
        assert verdict.reason is TriageReason.READY_FOR_REVIEW
        assert verdict.detail == ""

    def test_author_unsure_carries_the_hedge(self) -> None:
        verdict = triage(_unreviewed(author_unsure=True))

        assert verdict.action is TriageAction.REQUEST_REVIEW
        assert verdict.detail == HEDGED_REVIEW_REQUEST_NOTE

    @pytest.mark.parametrize("ci", [CiState.PENDING, CiState.UNKNOWN])
    def test_ci_not_confirmed_green_waits(self, ci: CiState) -> None:
        verdict = triage(_unreviewed(ci=ci))

        assert verdict.action is TriageAction.WAIT
        assert verdict.reason is TriageReason.CI_NOT_GREEN

    def test_our_merge_request_is_never_proposed_as_a_draft_whatever_its_age(self) -> None:
        assert "propose_draft" not in {action.value for action in TriageAction}
        assert triage(_unreviewed()).action is TriageAction.REQUEST_REVIEW


class TestReviewRequested:
    def test_approved_needs_nothing(self) -> None:
        verdict = triage(_reviewed(approved=True, idle_since_review_requested=90 * _DAY))

        assert verdict.action is TriageAction.NONE
        assert verdict.reason is TriageReason.APPROVED

    def test_engineering_repo_pings_the_group_after_one_idle_day(self) -> None:
        verdict = triage(_reviewed(repo_owner=RepoOwner.ENGINEERING, idle_since_review_requested=_DAY))

        assert verdict.action is TriageAction.GROUP_PING
        assert verdict.reason is TriageReason.NAG_INTERVAL_EXCEEDED

    def test_engineering_repo_waits_inside_the_one_day_window(self) -> None:
        verdict = triage(_reviewed(repo_owner=RepoOwner.ENGINEERING, idle_since_review_requested=_DAY / 2))

        assert verdict.action is TriageAction.WAIT
        assert verdict.reason is TriageReason.WITHIN_NAG_INTERVAL

    def test_devops_repo_is_more_patient_than_engineering(self) -> None:
        """The same 3 idle days that ping an engineering repo still wait on a DevOps one."""
        devops = _reviewed(repo_owner=RepoOwner.DEVOPS, idle_since_review_requested=3 * _DAY)

        assert triage(devops).action is TriageAction.WAIT

    def test_devops_repo_pings_once_its_own_window_passes(self) -> None:
        devops = _reviewed(repo_owner=RepoOwner.DEVOPS, idle_since_review_requested=8 * _DAY)

        assert triage(devops).action is TriageAction.GROUP_PING

    def test_unknown_owner_gets_the_patient_window(self) -> None:
        assert MrFacts().repo_owner is RepoOwner.DEVOPS
        assert triage(_reviewed(idle_since_review_requested=3 * _DAY)).action is TriageAction.WAIT


class TestFallbackIsNeverASilentNoOp:
    def test_indeterminate_review_request_asks_the_owner(self) -> None:
        verdict = triage(MrFacts(ci=CiState.GREEN))

        assert verdict.action is TriageAction.ASK_OWNER
        assert verdict.reason is TriageReason.INDETERMINATE

    def test_a_bare_fact_set_still_produces_an_action(self) -> None:
        assert triage(MrFacts()).action is TriageAction.ASK_OWNER
