from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.gates.e2e_mandatory_gate import evaluate_e2e_mandatory
from teatree.core.models import Ticket, Worktree
from teatree.seam_default.overlay import DefaultOverlay

pytestmark = pytest.mark.usefixtures("e2e_scene")

_SHA = "d" * 40
_REFUSED = "[gate:e2e_mandatory] REFUSED"
_IMPACTING = "deploy/token_pool.sh"


def _factory_ticket_without_an_issue_url() -> Ticket:
    ticket = Ticket.objects.create(issue_url="", overlay="t3-teatree")
    Worktree.objects.create(overlay="t3-teatree", ticket=ticket, repo_path="example-factory", branch=f"{ticket.pk}-fix")
    return ticket


def _verdict(overlay: DefaultOverlay) -> str:
    ticket = _factory_ticket_without_an_issue_url()
    with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=overlay):
        return evaluate_e2e_mandatory(ticket, read_head=lambda: _SHA, read_diff=lambda: [_IMPACTING])


class TestATicketWithNoIssueUrlIsScopedByTheRepoTheOverlayNamesForItsWorktrees(TestCase):
    def test_a_ticket_whose_worktree_repo_the_overlay_exempts_passes(self) -> None:
        assert _verdict(DefaultOverlay()) == ""

    def test_core_keeps_the_per_path_classifier_when_the_overlay_names_no_worktree_repo(self) -> None:
        overlay = DefaultOverlay()
        with patch.object(overlay, "ticket_repo_exempt_from_mandatory_e2e", None):
            assert _verdict(overlay).startswith(_REFUSED)
