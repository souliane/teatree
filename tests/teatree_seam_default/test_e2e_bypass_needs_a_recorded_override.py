"""The default overlay accepts a human's bypass of the mandatory e2e run only on a ticket with a recorded override reason.

Without that reason the gate passes only with a green run posted at the reviewed head. With it, a bypass recorded by a
person for the exact head passes once and leaves an audit row. The controls are the run at the head, which must pass,
and the run at another head, which must not.
"""

from typing import cast
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.gates.e2e_mandatory_gate import evaluate_e2e_mandatory
from teatree.core.models import E2EBypassApproval, E2EBypassApprovalError, E2EBypassAudit, E2eMandatoryRun, Ticket
from teatree.core.models.e2e_mandatory_run import E2eRunEvidence
from teatree.seam_default.overlay import DefaultOverlay

_SHA = "d" * 40
_OTHER_SHA = "e" * 40
_APPROVER = "a.reviewer"
_CLIENT = "example-group/example-client"
_ISSUE = f"https://gitlab.com/{_CLIENT}/-/work_items/86"
_NOTE = f"https://gitlab.com/{_CLIENT}/-/merge_requests/9001#note_5001"
_VISIBLE = "apps/web/src/app/order.component.ts"
_SPEC = "e2e/specs/specs/page.spec.ts"
_REFUSED = "[gate:e2e_mandatory] REFUSED"

pytestmark = [
    pytest.mark.filterwarnings(
        "ignore:In Typer, only the parameter 'autocompletion' is supported.*:DeprecationWarning",
    ),
    pytest.mark.usefixtures("e2e_scene"),
]


_REASON = "the owner asked: skip the e2e for this ticket"


class TestABypassNeedsARecordedOverrideReason(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url=_ISSUE, overlay="t3-teatree")

    def _override(self, reason: str = _REASON) -> None:
        self.ticket.merge_extra(set_keys={"dod_e2e_override": {"reason": reason}})

    def _verdict(self, *spec_changes: str) -> str:
        return evaluate_e2e_mandatory(self.ticket, read_head=lambda: _SHA, read_diff=lambda: [_VISIBLE, *spec_changes])

    def _record(self, approver: str = _APPROVER) -> E2EBypassApproval:
        return E2EBypassApproval.record(ticket=self.ticket, head_sha=_SHA, approver_id=approver)

    def test_without_a_recorded_reason_no_bypass_can_be_recorded(self) -> None:
        assert DefaultOverlay().e2e_bypass_allowed_for(self.ticket) is False

        with pytest.raises(E2EBypassApprovalError, match="accepts no bypass"):
            self._record()

        assert not E2EBypassApproval.objects.filter(ticket=self.ticket).exists()

    def test_a_blank_reason_is_no_reason(self) -> None:
        for reason in ("", "   "):
            with self.subTest(reason=reason):
                self._override(reason)

                with pytest.raises(E2EBypassApprovalError, match="accepts no bypass"):
                    self._record()

    def test_without_a_reason_the_refusal_names_the_owner_card_route(self) -> None:
        verdict = self._verdict()

        assert _REFUSED in verdict
        assert f"ticket e2e-bypass {self.ticket.pk}" in verdict
        assert "accepts no user bypass" not in verdict

    def test_the_bypass_verb_records_nothing_without_a_reason(self) -> None:
        with patch("teatree.core.management.commands.ticket.Command._resolve_ticket", return_value=self.ticket):
            result = cast(
                "dict[str, object]",
                call_command("ticket", "e2e-bypass", str(self.ticket.pk), "--head-sha", _SHA),
            )

        assert result["recorded"] is False
        assert not E2EBypassApproval.objects.filter(ticket=self.ticket).exists()

    def test_with_a_reason_a_person_records_a_bypass_that_passes_once_and_is_audited(self) -> None:
        self._override()

        self._record()

        assert self._verdict() == ""
        assert E2EBypassAudit.objects.filter(ticket=self.ticket).count() == 1
        assert E2EBypassApproval.has_unconsumed(self.ticket, _SHA) is False
        assert self._verdict().startswith(_REFUSED)

    def test_the_bypass_binds_to_the_exact_head(self) -> None:
        self._override()
        E2EBypassApproval.record(ticket=self.ticket, head_sha=_OTHER_SHA, approver_id=_APPROVER)

        assert self._verdict().startswith(_REFUSED)
        assert E2EBypassApproval.has_unconsumed(self.ticket, _OTHER_SHA) is True

    def test_an_agent_maker_or_loop_approver_is_refused_even_with_a_reason(self) -> None:
        self._override()

        for approver in ("coding-agent", "maker:claude", "loop"):
            with (
                self.subTest(approver=approver),
                pytest.raises(E2EBypassApprovalError, match="maker/coding-agent/loop"),
            ):
                self._record(approver)

        assert not E2EBypassApproval.objects.filter(ticket=self.ticket).exists()

    def test_a_bypass_row_made_without_a_reason_does_not_pass_the_gate_and_stays_unconsumed(self) -> None:
        E2EBypassApproval.objects.create(ticket=self.ticket, head_sha=_SHA, approver_id=_APPROVER)

        verdict = self._verdict()

        assert verdict.startswith(_REFUSED)
        assert "record-e2e-run" in verdict
        assert f"ticket e2e-bypass {self.ticket.pk}" in verdict
        assert E2EBypassApproval.has_unconsumed(self.ticket, _SHA) is True
        assert not E2EBypassAudit.objects.filter(ticket=self.ticket).exists()

    def test_a_green_posted_dev_run_of_the_changed_spec_at_the_reviewed_head_passes(self) -> None:
        E2eMandatoryRun.record_evidence(
            ticket=self.ticket,
            head_sha=_SHA,
            spec=_SPEC,
            evidence=E2eRunEvidence(result="green", posted_url=_NOTE, target="dev"),
        )

        assert self._verdict(_SPEC) == ""

    def test_a_runtime_frontend_change_that_adds_no_spec_is_refused_whatever_ran(self) -> None:
        E2eMandatoryRun.record_evidence(
            ticket=self.ticket,
            head_sha=_SHA,
            spec=_SPEC,
            evidence=E2eRunEvidence(result="green", posted_url=_NOTE, target="dev"),
        )

        verdict = self._verdict()

        assert verdict.startswith(_REFUSED)
        assert "adds or edits no e2e spec" in verdict

    def test_a_green_posted_run_at_another_head_does_not_pass(self) -> None:
        E2eMandatoryRun.record(ticket=self.ticket, head_sha=_OTHER_SHA, spec=_SPEC, result="green", posted_url=_NOTE)

        assert self._verdict().startswith(_REFUSED)
