"""Tests for :class:`SelfPrReviewClaim` — the codex/self-PR review dispatch claim.

The marker was the fourth claim on the review dispatch path and the last one still
shaped as the defect an earlier change fixed on its siblings: ``get_or_create`` with no terminal
state, no deadline and no reaper. These tests pin both halves — the dedup that must
survive, and the expiry re-arm that closes the permanent block.
"""

import datetime as dt

import pytest
from django.utils import timezone

from teatree.core.models import AutoReviewDispatch, MRReviewLock, ReviewVerdict, SelfPrReviewClaim
from teatree.core.models.per_head_claim import MAX_DISPATCH_ATTEMPTS

pytestmark = pytest.mark.django_db

SLUG = "souliane/teatree"
PR_ID = 1254
HEAD = "feedfacecafebabe1234567890abcdef12345678"


def _expire(row: SelfPrReviewClaim) -> None:
    """Push the claim's deadline into the past — the dispatched review never came back."""
    SelfPrReviewClaim.objects.filter(pk=row.pk).update(deadline=timezone.now() - dt.timedelta(minutes=1))


class TestClaimDedupSurvives:
    """The earlier contract, unchanged: one dispatch per head while the claim is live."""

    def test_a_fresh_head_claims(self) -> None:
        row = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD, overlay="teatree", variant="codex:review")

        assert row is not None
        assert row.overlay == "teatree"
        assert row.variant == "codex:review"

    def test_live_headless_dispatch_blocks_codex_claim(self) -> None:
        assert AutoReviewDispatch.enqueue(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is not None

        assert SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is None

    @pytest.mark.parametrize("attempts", [1, MAX_DISPATCH_ATTEMPTS])
    def test_expired_headless_dispatch_does_not_block_codex_claim(self, attempts: int) -> None:
        row = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)
        assert row is not None
        AutoReviewDispatch.objects.filter(pk=row.pk).update(
            deadline=timezone.now() - dt.timedelta(minutes=1), attempts=attempts
        )

        assert SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is not None

    def test_a_second_claim_on_a_live_row_is_refused(self) -> None:
        assert SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is not None

        assert SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is None
        assert SelfPrReviewClaim.objects.count() == 1

    def test_a_new_head_claims_a_fresh_row(self) -> None:
        SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)

        assert SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha="0" * 40) is not None

    def test_blank_identifiers_never_claim(self) -> None:
        assert SelfPrReviewClaim.claim(slug="", pr_id=PR_ID, head_sha=HEAD) is None
        assert SelfPrReviewClaim.claim(slug=SLUG, pr_id=0, head_sha=HEAD) is None
        assert SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha="") is None
        assert SelfPrReviewClaim.objects.count() == 0

    def test_str_renders_slug_pr_and_short_head(self) -> None:
        row = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)

        assert row is not None
        assert str(row) == f"self-pr-review-claim<{row.pk}:{SLUG}#{PR_ID}@{HEAD[:8]}>"


class TestExpiredClaimIsReArmable:
    """A dispatched review that died must not block its head forever.

    Pre-fix the row had no ``deadline`` at all, so every test here is RED on the
    unbounded ``get_or_create``: the second claim returned ``None`` regardless of
    how long the first had been stranded.
    """

    def test_a_live_claim_is_not_re_armable(self) -> None:
        row = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)
        assert row is not None
        assert row.deadline is not None
        assert row.deadline > timezone.now()

        assert SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is None

    def test_an_expired_claim_re_arms(self) -> None:
        first = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)
        assert first is not None
        _expire(first)

        again = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)

        assert again is not None, "an expired codex claim whose review died must be re-armable"
        assert again.pk == first.pk, "the re-arm reclaims the row, it never inserts a duplicate"

    def test_re_arming_increments_attempts(self) -> None:
        first = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)
        assert first is not None
        assert first.attempts == 1
        _expire(first)

        again = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)

        assert again is not None
        assert again.attempts == 2

    def test_the_re_armed_claim_gets_a_fresh_deadline(self) -> None:
        first = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)
        assert first is not None
        _expire(first)

        again = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)

        assert again is not None
        assert again.deadline is not None
        assert again.deadline > timezone.now()

    def test_a_null_deadline_is_never_stolen_by_expiry(self) -> None:
        """Legacy rows carry no deadline and keep the earlier permanent block."""
        row = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)
        assert row is not None
        SelfPrReviewClaim.objects.filter(pk=row.pk).update(deadline=None)

        assert SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is None


class TestResolvedIsTerminal:
    def test_a_later_verdict_retires_an_unverified_claim(self) -> None:
        row = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)
        assert row is not None
        assert SelfPrReviewClaim.mark_unverified(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is True

        assert SelfPrReviewClaim.mark_resolved(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is True
        row.refresh_from_db()
        assert row.state == SelfPrReviewClaim.State.RESOLVED
        assert SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is None

    def test_a_resolved_claim_is_never_re_armed(self) -> None:
        row = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)
        assert row is not None
        assert SelfPrReviewClaim.mark_resolved(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is True
        _expire(row)

        assert SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is None, (
            "a verdict covers this exact tree — re-arming it would be review churn"
        )

    def test_mark_resolved_normalizes_the_head(self) -> None:
        SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)

        assert SelfPrReviewClaim.mark_resolved(slug=f" {SLUG} ", pr_id=PR_ID, head_sha=HEAD.upper()) is True

    def test_resolving_an_unclaimed_head_is_a_no_op(self) -> None:
        assert SelfPrReviewClaim.mark_resolved(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is False

    def test_recording_a_verdict_resolves_the_marker(self) -> None:
        row = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)
        assert row is not None

        ReviewVerdict.record(
            slug=SLUG,
            pr_id=PR_ID,
            reviewed_sha=HEAD,
            verdict=ReviewVerdict.Verdict.MERGE_SAFE,
            reviewer_identity="cold-reviewer",
        )

        row.refresh_from_db()
        assert row.state == SelfPrReviewClaim.State.RESOLVED
        assert row.resolved_at is not None


class TestSaturation:
    def test_an_expired_claim_with_budget_left_is_not_saturated(self) -> None:
        row = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)
        assert row is not None
        _expire(row)

        assert SelfPrReviewClaim.saturated().count() == 0

    def test_a_claim_that_spent_its_budget_is_refused_and_reported(self) -> None:
        row = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)
        assert row is not None
        for _ in range(MAX_DISPATCH_ATTEMPTS - 1):
            _expire(row)
            row = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)
            assert row is not None
        assert row.attempts == MAX_DISPATCH_ATTEMPTS

        _expire(row)

        assert SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is None
        assert SelfPrReviewClaim.saturated().count() == 1

    def test_the_last_attempt_is_not_saturated_while_its_deadline_is_live(self) -> None:
        row = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)
        assert row is not None
        for _ in range(MAX_DISPATCH_ATTEMPTS - 1):
            _expire(row)
            row = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)
            assert row is not None

        assert row.attempts == MAX_DISPATCH_ATTEMPTS
        assert SelfPrReviewClaim.saturated().count() == 0


NEW_HEAD = "0badc0de1234567890abcdef1234567890abcdef"


class TestARefusedHeadIsTerminalButThePrIsNot:
    """The same terminal as the ledger's, on the path that armed most refusals.

    Most review runs that hit the checks-contradiction refusal are armed by THIS
    claim. The latch is nonetheless deliberately late: the refusal compares two fields of
    one reviewer's envelope, and most heads that hit it recorded a verdict at the
    SAME head afterwards. So a
    refusal below :data:`MAX_DISPATCH_ATTEMPTS` changes nothing, and at the bound it renames
    a claim that was spent either way.
    """

    @staticmethod
    def _exhaust(head: str = HEAD) -> SelfPrReviewClaim:
        """Drive the head's claim to its last attempt — the only state the latch acts on."""
        row = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=head)
        assert row is not None
        while row.attempts < MAX_DISPATCH_ATTEMPTS:
            _expire(row)
            row = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=head)
            assert row is not None
        return row

    def test_a_refusal_below_the_bound_leaves_the_head_re_armable(self) -> None:
        """The correction: with budget left, a refusal must change nothing at all."""
        row = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)
        assert row is not None
        assert row.attempts < MAX_DISPATCH_ATTEMPTS

        assert SelfPrReviewClaim.mark_refused(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is False
        row.refresh_from_db()
        assert row.state == SelfPrReviewClaim.State.DISPATCHED

        _expire(row)
        assert SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is not None

    def test_a_refused_head_is_never_re_armed_even_past_its_deadline(self) -> None:
        row = self._exhaust()
        assert SelfPrReviewClaim.mark_refused(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is True
        row.refresh_from_db()
        assert row.state == SelfPrReviewClaim.State.REFUSED

        _expire(row)

        assert SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is None

    def test_a_live_claim_at_another_head_survives_the_refusal(self) -> None:
        # Two live claims, one PR — the shape a push mid-review produces on this path,
        # which takes no per-MR lock. A latch keyed on the PR would take both.
        self._exhaust()
        pushed = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=NEW_HEAD)
        assert pushed is not None

        assert SelfPrReviewClaim.mark_refused(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is True

        pushed.refresh_from_db()
        assert pushed.state == SelfPrReviewClaim.State.DISPATCHED, (
            "a refusal at one head latched a DIFFERENT head's live claim on the same PR"
        )

    def test_a_new_head_on_a_refused_pr_arms_normally(self) -> None:
        self._exhaust()
        SelfPrReviewClaim.mark_refused(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)

        rearmed = SelfPrReviewClaim.claim(slug=SLUG, pr_id=PR_ID, head_sha=NEW_HEAD, variant="claude:review")

        assert rearmed is not None
        assert rearmed.state == SelfPrReviewClaim.State.DISPATCHED
        assert SelfPrReviewClaim.objects.filter(slug=SLUG, pr_id=PR_ID).count() == 2

    def test_the_unique_key_is_per_head_so_a_new_head_is_a_different_row(self) -> None:
        # Read off the schema rather than inferred: nothing keyed on (slug, pr_id) alone
        # can be latched by a refusal at one head.
        key = next(
            constraint
            for constraint in SelfPrReviewClaim._meta.constraints
            if constraint.name == "uniq_codexreviewmarker_slug_pr_sha"
        )
        assert list(key.fields) == ["slug", "pr_id", "head_sha"]

    def test_the_latch_moves_the_head_off_the_saturation_ledger_onto_a_named_cause(self) -> None:
        # The surface swap, both directions, so it can never happen silently.
        row = self._exhaust()
        _expire(row)
        assert SelfPrReviewClaim.saturated().count() == 1

        SelfPrReviewClaim.mark_refused(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)

        assert SelfPrReviewClaim.saturated().count() == 0

    def test_mark_refused_normalizes_the_head(self) -> None:
        self._exhaust()

        assert SelfPrReviewClaim.mark_refused(slug=f" {SLUG} ", pr_id=PR_ID, head_sha=HEAD.upper()) is True

    def test_refusing_an_unclaimed_head_is_a_no_op(self) -> None:
        assert SelfPrReviewClaim.mark_refused(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is False

    def test_a_resolved_claim_is_not_downgraded_to_refused(self) -> None:
        # A verdict already covers this tree; a later refusal must not erase that record.
        row = self._exhaust()
        SelfPrReviewClaim.mark_resolved(slug=SLUG, pr_id=PR_ID, head_sha=HEAD)

        assert SelfPrReviewClaim.mark_refused(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is False
        row.refresh_from_db()
        assert row.state == SelfPrReviewClaim.State.RESOLVED

    def test_refusing_frees_no_per_mr_lock_this_path_never_took(self) -> None:
        """Any lock held for this PR belongs to somebody else — this path takes none."""
        MRReviewLock.acquire(slug=SLUG, pr_id=PR_ID, holder="manual-reviewer")
        self._exhaust()

        assert SelfPrReviewClaim.mark_refused(slug=SLUG, pr_id=PR_ID, head_sha=HEAD) is True

        assert MRReviewLock.objects.get(slug=SLUG, pr_id=PR_ID).state == MRReviewLock.State.REVIEW_DISPATCHED
