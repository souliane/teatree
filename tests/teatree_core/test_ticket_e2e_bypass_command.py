"""``ticket e2e-bypass`` only raises the owner's card; the owner's approval of it records the bypass for that head."""

from typing import cast
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.gates.e2e_waiver import take_owner_e2e_waiver
from teatree.core.models import DeferredQuestion, E2EBypassApproval, Ticket
from teatree.core.overlays.review import ReviewHooks
from tests._overlay_hooks import StubOverlay

_SHA = "8" * 40


class _NoBypassReview(ReviewHooks):
    def e2e_bypass_allowed(self) -> bool:
        return False


class _NoBypassOverlay(_NoBypassReview, StubOverlay):
    pass


pytestmark = pytest.mark.filterwarnings(
    "ignore:In Typer, only the parameter 'autocompletion' is supported.*:DeprecationWarning",
)


class TestE2EBypassCommand(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url="https://example.com/i/60", overlay="t3-teatree")

    def _run(self, *flags: str) -> dict[str, object]:
        with patch("teatree.core.management.commands.ticket.Command._resolve_ticket", return_value=self.ticket):
            return cast(
                "dict[str, object]",
                call_command("ticket", "e2e-bypass", str(self.ticket.pk), *flags),
            )

    def test_asks_the_owner_and_records_no_bypass(self) -> None:
        result = self._run("--head-sha", _SHA)
        assert result["recorded"] is False
        assert result["asked"] is True
        assert DeferredQuestion.objects.get(pk=cast("int", result["card"])).is_pending
        assert E2EBypassApproval.has_unconsumed(self.ticket, _SHA) is False

    def test_without_the_owners_approval_nothing_is_waived(self) -> None:
        self._run("--head-sha", _SHA)
        assert take_owner_e2e_waiver(self.ticket, _SHA) is False
        assert E2EBypassApproval.has_unconsumed(self.ticket, _SHA) is False

    def test_refuses_bad_sha(self) -> None:
        result = self._run("--head-sha", "nope")
        assert result["recorded"] is False
        assert not DeferredQuestion.objects.exists()

    def test_refuses_when_the_overlay_accepts_no_bypass(self) -> None:
        with patch("teatree.core.gates.e2e_waiver.get_overlay", return_value=_NoBypassOverlay()):
            result = self._run("--head-sha", _SHA)

        assert result["recorded"] is False
        assert "accepts no bypass" in str(result["error"])
        assert not DeferredQuestion.objects.exists()
