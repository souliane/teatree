import os
import subprocess
import sys
import textwrap
from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.approvals.owner_reviewer import OwnerReviewerScanner
from teatree.colleague_review.review_rerequest import ReviewReRequestScanner
from teatree.core.backend_factory import OverlayBackends
from teatree.core.overlay import OverlayBase
from teatree.loop.domain_jobs import _followup_jobs_for_overlay
from teatree.loop.scanners.base import Scanner
from teatree.loop.scanners.review_request_send import ReviewRequestSendScanner
from teatree.merge_critic.critic_first_run import CriticFirstRunDigestScanner
from teatree.merge_gates.own_mr_merge import OwnMrMergeScanner
from teatree.owner_asks.scanner import OwnerAskLoopScanner
from teatree.seam_default.overlay import DefaultOverlay

_FACTORY_COLLEAGUE_SCANNERS = {ReviewReRequestScanner, OwnMrMergeScanner, OwnerReviewerScanner}
_FACTORY_SCANNERS = {*_FACTORY_COLLEAGUE_SCANNERS, CriticFirstRunDigestScanner, OwnerAskLoopScanner}


def _scanners(name: str, *, held: bool, overlay: OverlayBase | None) -> list[Scanner]:
    backend = OverlayBackends(
        name=name, hosts=(MagicMock(),), messaging=MagicMock(), identities=("the-owner",), overlay=overlay
    )
    with patch("teatree.loop.colleague_selection.colleague_action_allowed", return_value=not held):
        return [job.scanner for job in _followup_jobs_for_overlay(backend)]


def _scanner_types(name: str, *, held: bool, overlay: OverlayBase | None = None) -> set[type]:
    return {type(scanner) for scanner in _scanners(name, held=held, overlay=overlay)}


class TestTheOverlayFollowupScannersRunBesideTheCoreOnes(TestCase):
    def test_they_run_for_the_factory_overlay_while_egress_is_allowed(self) -> None:
        assert _scanner_types("t3-teatree", held=False, overlay=DefaultOverlay()) >= _FACTORY_SCANNERS

    def test_a_preset_holding_every_action_keeps_only_the_non_colleague_scanners(self) -> None:
        held = _scanner_types("t3-teatree", held=True, overlay=DefaultOverlay())

        assert not held & _FACTORY_COLLEAGUE_SCANNERS
        assert {CriticFirstRunDigestScanner, OwnerAskLoopScanner} <= held

    def test_they_do_not_run_for_another_overlay(self) -> None:
        assert not _scanner_types("t3-another", held=False, overlay=DefaultOverlay()) & _FACTORY_SCANNERS

    def test_they_do_not_run_without_the_overlay_that_guards_a_loop_merge(self) -> None:
        assert not _scanner_types("t3-teatree", held=False) & _FACTORY_SCANNERS

    def test_the_merge_scanner_is_held_by_the_overlays_own_loop_merge_guard(self) -> None:
        overlay = DefaultOverlay()

        [merge_scanner] = [
            scanner
            for scanner in _scanners("t3-teatree", held=False, overlay=overlay)
            if isinstance(scanner, OwnMrMergeScanner)
        ]

        assert merge_scanner.merge_guard == overlay.loop_merge_guard


_AGENT_SDKS = ("claude_agent_sdk", "anthropic", "pydantic_ai", "openai", "mcp")


def test_a_fresh_tick_process_builds_the_factory_scanners_without_loading_an_agent_sdk() -> None:
    probe = textwrap.dedent(
        f"""
        import sys
        from unittest.mock import MagicMock
        import django
        django.setup()
        from teatree.core.backend_factory import OverlayBackends
        from teatree.seam_default.overlay import DefaultOverlay
        overlay = DefaultOverlay()
        backend = OverlayBackends(name="t3-teatree", hosts=(MagicMock(),), messaging=MagicMock(), overlay=overlay)
        built = overlay.get_followup_scanners(backend)
        print(len(built), sorted(name for name in {_AGENT_SDKS!r} if name in sys.modules))
        """
    )
    env = {**os.environ, "DJANGO_SETTINGS_MODULE": "teatree.settings"}
    result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, check=False, env=env)

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip().splitlines()[-1] == "9 []"


class TestOnlyOneSenderActsOnAReadyMergeRequest(TestCase):
    def test_the_factory_overlay_posts_its_own_first_review_requests_without_cores_sender(self) -> None:
        assert ReviewRequestSendScanner not in _scanner_types("t3-teatree", held=False, overlay=DefaultOverlay())

    def test_another_overlay_keeps_cores_sender(self) -> None:
        assert ReviewRequestSendScanner in _scanner_types("t3-another", held=False, overlay=DefaultOverlay())
