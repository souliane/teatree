import datetime as dt
from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.core.backend_protocols import PrOpenState
from teatree.core.models import MergeClear
from teatree.core.overlay_loader import get_overlay
from teatree.loop.self_improve.detectors.forgotten_merge import ForgottenMergeDetector
from teatree.seam_default.credentials import FACTORY_OVERLAY

_SLUG = "example-group/tooling/billingapi"
_NOW = dt.datetime(2026, 10, 25, 7, 0, tzinfo=dt.UTC)


class TestAClearTheOverlaySaysTheMergeCriticHoldsIsNotAForgottenMerge(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("django.utils.timezone.now", return_value=_NOW))
        clear = MergeClear.objects.create(
            pr_id=1,
            slug=_SLUG,
            host_kind="gitlab",
            reviewed_sha="a" * 40,
            reviewer_identity="cold-reviewer-independent",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
        )
        MergeClear.objects.filter(pk=clear.pk).update(issued_at=_NOW - dt.timedelta(hours=2))
        self.review = get_overlay(FACTORY_OVERLAY)

    def reported(self) -> list[int]:
        scan = ForgottenMergeDetector(read_state=lambda _url: PrOpenState.OPEN).detect_checked()
        return [report.payload["pr_id"] for report in scan.reports]

    def test_a_clear_the_overlay_holds_is_not_reported(self) -> None:
        with patch.object(self.review, "clear_held_by_critic", MagicMock(return_value=True)) as held:
            assert self.reported() == []

        [(clear,), kwargs] = held.call_args
        assert (clear.pr_id, kwargs) == (1, {"cutoff": _NOW - ForgottenMergeDetector().age_threshold})

    def test_a_clear_the_overlay_does_not_hold_is_reported(self) -> None:
        with patch.object(self.review, "clear_held_by_critic", MagicMock(return_value=False)):
            assert self.reported() == [1]

    def test_core_reports_the_clear_when_no_overlay_answers(self) -> None:
        with patch.object(self.review, "clear_held_by_critic", None):
            assert self.reported() == [1]

    def test_the_hook_asks_the_overlays_critic_round_bound(self) -> None:
        clear, cutoff = MagicMock(), _NOW
        with patch("teatree.merge_critic.critic_rounds.held_by_the_merge_critic", return_value=True) as held:
            assert self.review.clear_held_by_critic(clear, cutoff=cutoff) is True

        held.assert_called_once_with(clear, cutoff=cutoff)
