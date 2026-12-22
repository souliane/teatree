"""``pr create`` and the mandatory-E2E gate.

A customer-display-impacting change without published green E2E evidence at the reviewed tree opens its MR, but
its review request waits for that evidence; the merge CLEAR keeps refusing it until then.
"""

import os
import tempfile
from pathlib import Path
from typing import cast
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.gates.dod_gate import E2E_EVIDENCE_PENDING_KEY, DodLocalE2EError, check_e2e_before_review
from teatree.core.management.commands._ship import checks as ship_checks
from teatree.core.management.commands._ship.gates import run_e2e_mandatory_gate
from teatree.core.models import E2eMandatoryRun, Ticket, Worktree
from teatree.core.overlays.review import ReviewHooks
from teatree.personal_actions import PERSONAL_ACTIONS_SETTING
from tests._git_repo import make_git_repo, run_git
from tests._overlay_hooks import StubOverlay

from ._shared import _MOCK_OVERLAY, _shippable_ticket

pytestmark = pytest.mark.filterwarnings(
    "ignore:In Typer, only the parameter 'autocompletion' is supported.*:DeprecationWarning",
)

_SHA = "7" * 40


class _ImpactingReview(ReviewHooks):
    def classify_customer_display_impact(self, changed_files: list[str]) -> bool:
        _ = changed_files
        return True


class _ImpactingOverlay(_ImpactingReview, StubOverlay):
    pass


@pytest.mark.usefixtures("readable_ship_tree")
class TestPrCreateE2EMandatory(TestCase):
    """On an instance whose merge checks e2e (it lists actions, and merging without e2e is not one)."""

    def _create(self, ticket: Ticket, *, actions: str = "own_mr_merge", readable: bool = True) -> dict[str, object]:
        self.enterContext(patch.dict(os.environ, {PERSONAL_ACTIONS_SETTING: actions}))
        self.enterContext(patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY))
        with (
            patch.object(ship_checks, "run_visual_qa_gate", return_value=None),
            patch.object(ship_checks, "validate_pr_metadata", return_value=None),
            patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_ImpactingOverlay()),
            patch("teatree.core.management.commands._ship.gates.git.head_sha", return_value=_SHA),
            patch(
                "teatree.core.management.commands._ship.gates.visual_qa.changed_files",
                return_value=["app/views.py"],
                side_effect=None if readable else OSError("no diff base"),
            ),
        ):
            return cast("dict[str, object]", call_command("pr", "create", str(ticket.id)))

    def _assert_opened_with_its_review_waiting_for_evidence(self, ticket: Ticket, result: dict[str, object]) -> None:
        ticket.refresh_from_db()
        assert result.get("allowed") is not False
        assert ticket.state == Ticket.State.PR_OPENED
        assert (ticket.extra or {}).get(E2E_EVIDENCE_PENDING_KEY) is True
        with pytest.raises(DodLocalE2EError, match="record-e2e-run"):
            ticket.request_review()

    def test_an_impacting_change_without_evidence_opens_its_mr_and_its_review_waits(self) -> None:
        ticket = _shippable_ticket()

        self._assert_opened_with_its_review_waiting_for_evidence(ticket, self._create(ticket))

    def test_company_default_opens_a_readable_change_without_holding_its_review(self) -> None:
        ticket = _shippable_ticket()
        result = self._create(ticket, actions="")
        ticket.refresh_from_db()
        assert result.get("allowed") is not False
        assert ticket.state == Ticket.State.PR_OPENED
        assert E2E_EVIDENCE_PENDING_KEY not in (ticket.extra or {})
        check_e2e_before_review(ticket)

    def test_company_default_opens_an_unreadable_change_with_its_review_waiting(self) -> None:
        ticket = _shippable_ticket()
        self._assert_opened_with_its_review_waiting_for_evidence(
            ticket, self._create(ticket, actions="", readable=False)
        )

    def test_allows_impacting_change_with_green_posted_evidence_at_sha(self) -> None:
        ticket = _shippable_ticket()
        E2eMandatoryRun.record(
            ticket=ticket,
            head_sha=_SHA,
            spec="e2e/x.spec.ts",
            result="green",
            posted_url="https://example.com/issues/1#note_1",
        )
        result = self._create(ticket)
        ticket.refresh_from_db()
        assert result.get("allowed") is not False
        assert ticket.state == Ticket.State.PR_OPENED
        assert E2E_EVIDENCE_PENDING_KEY not in (ticket.extra or {})

    def test_green_but_unposted_evidence_still_leaves_the_review_waiting(self) -> None:
        ticket = _shippable_ticket()
        E2eMandatoryRun.record(ticket=ticket, head_sha=_SHA, spec="e2e/x.spec.ts", result="green", posted_url="")

        self._assert_opened_with_its_review_waiting_for_evidence(ticket, self._create(ticket))


class TestShipE2EGateNeedsAReadableTree(TestCase):
    """The ship side binds to a tree git can read; one it cannot read did not run, never a pass."""

    def test_a_worktree_git_cannot_read_did_not_run(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/90")
        with tempfile.TemporaryDirectory() as not_a_repo:
            worktree = Worktree.objects.create(ticket=ticket, overlay="test", repo_path=not_a_repo, branch="feat")
            with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_ImpactingOverlay()):
                failure = run_e2e_mandatory_gate(ticket, worktree)

        assert failure is not None
        assert failure["error"].startswith("[gate:e2e_mandatory] DID NOT RUN")
        assert "HEAD" in failure["error"]

    def test_green_evidence_at_head_does_not_cover_a_diff_with_no_base_to_read(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/91")
        with tempfile.TemporaryDirectory() as tmp:
            repo = make_git_repo(Path(tmp) / "repo")
            head = run_git(repo, "rev-parse", "HEAD")
            E2eMandatoryRun.record(
                ticket=ticket,
                head_sha=head,
                spec="e2e/x.spec.ts",
                result="green",
                posted_url="https://example.com/issues/1#note_1",
            )
            worktree = Worktree.objects.create(ticket=ticket, overlay="test", repo_path=str(repo), branch="main")
            with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_ImpactingOverlay()):
                failure = run_e2e_mandatory_gate(ticket, worktree)

        assert failure is not None
        assert failure["error"].startswith("[gate:e2e_mandatory] DID NOT RUN")
