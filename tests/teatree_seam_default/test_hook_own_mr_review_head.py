from unittest.mock import MagicMock, patch

from django.test import SimpleTestCase

from teatree.agents.runner import _preflight
from teatree.core.overlay_loader import get_overlay
from teatree.seam_default.credentials import FACTORY_OVERLAY

_HELD_BY_THE_OVERLAY = object()
_HELD_BY_CORE = object()


def _preflight_of_a_review(task: MagicMock) -> object:
    return _preflight(task, phase="reviewing", overlay_skill_metadata=MagicMock())


class TestAnOwnMergeRequestReviewIsHeldOrArmedByTheOverlayBeforeCoreJudgesIt(SimpleTestCase):
    def setUp(self) -> None:
        self.review = get_overlay(FACTORY_OVERLAY)
        self.task = MagicMock()

    def test_a_hold_the_overlay_returns_ends_the_preflight_before_core_looks(self) -> None:
        with (
            patch.object(self.review, "hold_or_arm_review", return_value=_HELD_BY_THE_OVERLAY) as hook,
            patch("teatree.agents.runner.prepare_own_pr_review_head", return_value=None) as core,
        ):
            assert _preflight_of_a_review(self.task) is _HELD_BY_THE_OVERLAY

        hook.assert_called_once_with(self.task, phase="reviewing")
        core.assert_not_called()

    def test_core_judges_the_head_alone_when_the_overlay_neither_holds_nor_is_registered(self) -> None:
        with (
            patch.object(self.review, "hold_or_arm_review", None),
            patch("teatree.agents.runner.prepare_own_pr_review_head", return_value=_HELD_BY_CORE),
        ):
            assert _preflight_of_a_review(self.task) is _HELD_BY_CORE

    def test_the_hook_hands_the_task_to_the_overlays_own_merge_request_judge(self) -> None:
        with patch(
            "teatree.merge_gates.merge_request_review_head.hold_or_arm_review", return_value=_HELD_BY_THE_OVERLAY
        ):
            assert self.review.hold_or_arm_review(self.task, phase="reviewing") is _HELD_BY_THE_OVERLAY
