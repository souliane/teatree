from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.colleague_review.first_review_request import FirstReviewAsks
from teatree.core.models import RedMrFixAttempt, Ticket
from teatree.core.models.plan_decision import OWN_MR_FIX_ROUND_MARKER
from teatree.core.models.ticket_scheduling import PLANNING_HANDOFF_KEY
from teatree.core.overlay_loader import get_overlay
from teatree.core.review.mr_triage import TriageAction, TriageReason, TriageVerdict
from teatree.loop.dispatch_tables import DispatchAction
from teatree.loop.persistence import _handle_debug
from teatree.loop.scanners.mr_triage_scan import MrTriageScanner
from teatree.seam_default.credentials import FACTORY_OVERLAY

_MR = "https://gitlab.com/example-group/example-client/-/merge_requests/1"
_FACTORY_MR = "https://gitlab.com/example-group/tooling/example-factory/-/merge_requests/{}"


def _scan_ready(overlay: str) -> tuple[MagicMock, MagicMock]:
    scanner = MrTriageScanner(
        host=MagicMock(),
        overlay_name=overlay,
        identities=("the-owner",),
        allowed_url_prefixes=("https://gitlab.com/example-group/",),
    )
    verdict = TriageVerdict(action=TriageAction.REQUEST_REVIEW, reason=next(iter(TriageReason)))
    merge_requests = {_MR: {"title": "feat: one", "sha": "head1"}}
    with (
        patch("teatree.loop.scanners.mr_triage_scan.ask_mr_state") as owner_question,
        patch.object(FirstReviewAsks, "request") as first_ask,
        patch.object(MrTriageScanner, "_survey", return_value=SimpleNamespace(merge_requests=merge_requests)),
        patch.object(MrTriageScanner, "_facts"),
        patch("teatree.loop.scanners.mr_triage_scan.triage", return_value=verdict),
    ):
        scanner.scan()
    return owner_question, first_ask


class TestAReadyMergeRequestGoesToTheOverlaysFirstReviewRequest(TestCase):
    def test_it_is_posted_not_put_to_the_owner(self) -> None:
        owner_question, first_ask = _scan_ready(FACTORY_OVERLAY)

        first_ask.assert_called_once_with(url=_MR, pr={"title": "feat: one", "sha": "head1"})
        owner_question.assert_not_called()

    def test_without_the_hook_core_asks_the_owner(self) -> None:
        with patch.object(get_overlay(FACTORY_OVERLAY), "first_review_requests", None):
            owner_question, first_ask = _scan_ready(FACTORY_OVERLAY)

        first_ask.assert_not_called()
        owner_question.assert_called_once()

    def test_another_overlays_scanner_asks_the_owner_as_core_does(self) -> None:
        owner_question, first_ask = _scan_ready("t3-another")

        first_ask.assert_not_called()
        owner_question.assert_called_once()


def _fix_reason(url: str, kind: str, overlay: str) -> str:
    Ticket.objects.get_or_create(issue_url=url, defaults={"overlay": overlay, "role": Ticket.Role.AUTHOR})
    payload = {"pr_url": url, "fix_kind": kind, "head_sha": "a" * 40, "overlay": overlay}
    with (
        patch("teatree.loop.own_mr_fix_rounds.overlap_refusal", return_value=None),
        patch("teatree.loop.fix_dispatch._live_head", return_value=payload["head_sha"]),
    ):
        _handle_debug(DispatchAction(kind="agent", zone="t3:debug", detail="red", payload=payload))
    return str(Ticket.objects.get(issue_url=url).extra[PLANNING_HANDOFF_KEY]["reason"])


class TestARedMergeRequestFixReason(TestCase):
    def test_another_repositorys_merge_request_keeps_the_core_text(self) -> None:
        assert (
            _fix_reason(_MR, RedMrFixAttempt.Kind.CI_RED, FACTORY_OVERLAY)
            == f"{OWN_MR_FIX_ROUND_MARKER} Auto-scheduled red-MR fix — debug {_MR}"
        )
