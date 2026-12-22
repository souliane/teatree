"""``ticket clear`` enforces the mandatory-E2E gate.

The §17.4 CLEAR resolves the owner of the merge request and applies the merge
verdict to its diff and reviewed SHA. A run or waiver must cover that head.
"""

from io import StringIO
from typing import cast
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.gates.dod_gate import E2E_EVIDENCE_PENDING_KEY
from teatree.core.management.commands._clear_preflight import clear_preflight_refusal
from teatree.core.models import E2EBypassApproval, E2eMandatoryRun, PullRequest, Ticket, Worktree
from teatree.core.models.e2e_mandatory_run import E2eRunEvidence
from teatree.core.overlays.review import ReviewHooks
from tests._overlay_hooks import StubOverlay

_SHA = "9" * 40

pytestmark = [
    pytest.mark.usefixtures("readable_ship_tree"),
    pytest.mark.filterwarnings(
        "ignore:In Typer, only the parameter 'autocompletion' is supported.*:DeprecationWarning",
    ),
]


class _ImpactingReview(ReviewHooks):
    def classify_customer_display_impact(self, changed_files: list[str]) -> bool:
        _ = changed_files
        return True


class _ImpactingOverlay(_ImpactingReview, StubOverlay):
    pass


class _SpecChangingOverlay(_ImpactingOverlay):
    @staticmethod
    def e2e_specs_to_run(changed_files: list[str]) -> tuple[str, ...]:
        _ = changed_files
        return ("e2e/changed.spec.ts",)


class _SafeReview(ReviewHooks):
    def classify_customer_display_impact(self, changed_files: list[str]) -> bool:
        _ = changed_files
        return False


class _SafeOverlay(_SafeReview, StubOverlay):
    pass


def _clear(ticket: Ticket, **extra: object) -> dict[str, object]:
    return cast(
        "dict[str, object]",
        call_command(
            "ticket",
            "clear",
            "7",
            "org/repo",
            reviewed_sha=_SHA,
            reviewer_identity="reviewer-bob",
            ticket_id=ticket.pk,
            # The slug is bare and the fixture's issue_url names no forge host, so the
            # resolver has nothing to derive from; these tests are about the E2E gate,
            # and naming the forge is what lets them reach it.
            forge="github",
            **extra,
        ),
    )


def _publish_a_green_run_on_the_merge_request(ticket: Ticket) -> None:
    merge_request = "https://example.com/org/repo/-/merge_requests/7"
    PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=merge_request, repo="org/repo", iid="7")
    E2eMandatoryRun.record(ticket=ticket, head_sha=_SHA, spec="x", result="green", posted_url=f"{merge_request}#note_1")


def _refused_clear(ticket: Ticket) -> str:
    """The stderr of a gate-blocked ``ticket clear``, asserting the nonzero exit."""
    err = StringIO()
    with pytest.raises(SystemExit) as exc:
        _clear(ticket, stderr=err)
    assert exc.value.code == 1
    return err.getvalue()


class _ClearGateBase(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url="https://example.com/i/40", overlay="t3-teatree")
        Worktree.objects.create(
            ticket=self.ticket, overlay="t3-teatree", repo_path="/tmp/x", branch="b", extra={"worktree_path": "/tmp/x"}
        )
        # Pin the sibling pre-issue gates + schema so only the E2E gate decides.
        patcher_currency = patch(
            "teatree.core.management.commands._clear_preflight.check_clear_branch_currency", return_value=None
        )
        patcher_fork = patch(
            "teatree.core.management.commands._clear_preflight.check_clear_migration_fork", return_value=None
        )
        patcher_schema = patch("teatree.core.management.commands.ticket.require_current_schema", return_value=None)
        # ``org/repo`` is not a repo this machine's registry names, so issuance runs the
        # cross-repo reconcile — a LIVE forge read (nine ``gh`` calls) from a gate
        # unit test. Pin it to the identity the fixture's own slug already asserts.
        patcher_reconcile = patch(
            "teatree.core.merge.pr_slug_resolution._reconcile_slug_against_reviewed_sha",
            side_effect=lambda **kwargs: str(kwargs["initial_slug"]),
        )
        patcher_currency.start()
        patcher_fork.start()
        patcher_schema.start()
        patcher_reconcile.start()
        self.addCleanup(patcher_currency.stop)
        self.addCleanup(patcher_fork.stop)
        self.addCleanup(patcher_schema.stop)
        self.addCleanup(patcher_reconcile.stop)


class TestClearBlocks(_ClearGateBase):
    def test_impacting_no_evidence_blocks_clear(self) -> None:
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_ImpactingOverlay()):
            refusal = _refused_clear(self.ticket)
        assert "record-e2e-run" in refusal
        assert "e2e-bypass" in refusal


def _clear_of_the_mr_alone(pr_id: int, **extra: object) -> dict[str, object]:
    return cast(
        "dict[str, object]",
        call_command(
            "ticket",
            "clear",
            str(pr_id),
            "org/repo",
            reviewed_sha=_SHA,
            reviewer_identity="reviewer-bob",
            forge="github",
            **extra,
        ),
    )


class TestClearIssuedWithNoTicketIdForAMergeRequestATicketOwns(_ClearGateBase):
    """The merge loop issues every CLEAR with no ``--ticket-id``; the merge request knows its ticket."""

    def setUp(self) -> None:
        super().setUp()
        PullRequest.objects.create(
            ticket=self.ticket,
            overlay="t3-teatree",
            url="https://example.com/org/repo/-/merge_requests/7",
            repo="org/repo",
            iid="7",
        )

    def test_a_changed_spec_with_no_run_refuses_the_clear(self) -> None:
        err = StringIO()
        with (
            patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_SpecChangingOverlay()),
            pytest.raises(SystemExit) as exit_info,
        ):
            _clear_of_the_mr_alone(7, stderr=err)

        assert exit_info.value.code == 1
        assert "e2e/changed.spec.ts" in err.getvalue()

    def test_an_impacting_diff_without_a_spec_still_owes_evidence(self) -> None:
        errors = StringIO()
        with (
            patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_ImpactingOverlay()),
            pytest.raises(SystemExit) as failure,
        ):
            _clear_of_the_mr_alone(7, stderr=errors)

        assert failure.value.code == 1
        assert "record-e2e-run" in errors.getvalue()

    def test_a_merge_request_no_ticket_owns_is_not_gated_here(self) -> None:
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_SpecChangingOverlay()):
            result = _clear_of_the_mr_alone(8)

        assert result["issued"] is True

    def _clear_refusal_after_a_run_on(self, target: str) -> str | None:
        posted = "https://example.com/org/repo/-/merge_requests/7#note_1"
        E2eMandatoryRun.record_evidence(
            ticket=self.ticket,
            head_sha=_SHA,
            spec="e2e/changed.spec.ts",
            evidence=E2eRunEvidence(result="green", posted_url=posted, target=target),
        )
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_SpecChangingOverlay()):
            return clear_preflight_refusal(_SHA, None, slug="org/repo", pr_id=7)

    def test_the_default_leg_of_a_changed_spec_is_served_by_a_run_on_dev(self) -> None:
        assert self._clear_refusal_after_a_run_on("dev") is None

    def test_the_default_leg_of_a_changed_spec_is_served_by_a_run_on_qa(self) -> None:
        assert self._clear_refusal_after_a_run_on("qa") is None

    def test_the_default_leg_of_a_changed_spec_is_not_served_by_a_run_on_a_local_stack(self) -> None:
        assert self._clear_refusal_after_a_run_on("local") is not None


class TestClearOfAnMrOpenedBeforeItsEvidence(_ClearGateBase):
    """An MR that opened while its E2E evidence was pending still cannot be cleared for merge without it."""

    def setUp(self) -> None:
        super().setUp()
        Ticket.objects.filter(pk=self.ticket.pk).update(state=Ticket.State.PR_OPENED)
        self.ticket.refresh_from_db()
        self.ticket.merge_extra(set_keys={E2E_EVIDENCE_PENDING_KEY: True})

    def test_the_clear_is_refused_without_the_published_run(self) -> None:
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_ImpactingOverlay()):
            refusal = _refused_clear(self.ticket)
        assert "record-e2e-run" in refusal

    def test_the_clear_is_issued_with_the_published_run(self) -> None:
        _publish_a_green_run_on_the_merge_request(self.ticket)
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_ImpactingOverlay()):
            result = _clear(self.ticket)
        assert result["issued"] is True


class TestClearAllows(_ClearGateBase):
    def test_safe_overlay_allows_clear(self) -> None:
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_SafeOverlay()):
            result = _clear(self.ticket)
        assert result["issued"] is True

    def test_green_posted_evidence_at_sha_allows_clear(self) -> None:
        _publish_a_green_run_on_the_merge_request(self.ticket)
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_ImpactingOverlay()):
            result = _clear(self.ticket)
        assert result["issued"] is True

    def test_green_but_unposted_evidence_blocks_clear(self) -> None:
        E2eMandatoryRun.record(ticket=self.ticket, head_sha=_SHA, spec="x", result="green", posted_url="")
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_ImpactingOverlay()):
            refusal = _refused_clear(self.ticket)
        assert "record-e2e-run" in refusal

    def test_recorded_bypass_allows_clear(self) -> None:
        E2EBypassApproval.record(ticket=self.ticket, head_sha=_SHA, approver_id="souliane")
        with patch("teatree.core.gates.e2e_mandatory_gate.get_overlay", return_value=_ImpactingOverlay()):
            result = _clear(self.ticket)
        assert result["issued"] is True
        assert E2EBypassApproval.has_unconsumed(self.ticket, _SHA) is False
