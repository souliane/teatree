"""A self-review that passes moves its ticket on; one that cannot is refused at once, and says what it left out."""

from unittest.mock import patch

import pytest
from django_fsm.exceptions import TransitionConditionsUnmet

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.modelkit.task_failure_taxonomy import ANTI_VACUITY_REFUSAL_PREFIX
from teatree.core.models import Task, TaskAttempt, Ticket
from teatree.core.models.ticket_evidence import recorded_anti_vacuity_attestation
from teatree.core.repair_loop import max_phase_iterations
from teatree.core.tasks import _run_agent
from tests.factories import record_test_plan
from tests.teatree_agents.test_anti_vacuity_brief import _AnAuthorTicketWithAShippableDiff, _envelope
from tests.teatree_core._self_review_helpers import completed_self_review, head

PROOF: dict[str, object] = {
    "ac_coverage": "Each acceptance criterion has a test in the branch.",
    "proven_tests": ["tests/test_module.py::test_value"],
    "no_new_tests": False,
}


def _nit(index: int) -> dict[str, object]:
    return {
        "severity": "low",
        "kind": "nit",
        "basis": "executed",
        "necessity": "optional",
        "scope": "in_change",
        "subject": "code",
        "summary": f"the reason for the value is said nowhere ({index})",
        "file": f"module_{index}.py",
        "line": 1,
    }


class _ATestedTicket(_AnAuthorTicketWithAShippableDiff):
    def setUp(self) -> None:
        super().setUp()
        Ticket.objects.filter(pk=self.ticket.pk).update(state=Ticket.State.TESTED)
        self.ticket.refresh_from_db()
        record_test_plan(self.ticket)

    def nit_rounds(self, count: int) -> None:
        """*count* reviews that each named a code nit, and the coder's round that answered it."""
        for index in range(count):
            review = completed_self_review(
                self.ticket, "merge_safe", findings=[_nit(index)], reviewed_sha=head(index + 1)
            )
            Task.objects.create(
                ticket=self.ticket,
                session=review.session,
                phase="coding",
                parent_task=review,
                status=Task.Status.COMPLETED,
            )

    def returned(self, *, nit: bool = False, proof: dict[str, object] | None = None) -> dict[str, object]:
        envelope = _envelope(proof or {}, self.head)
        if proof is None:
            del envelope["anti_vacuity"]
        envelope["review_verdict"] = {
            "verdict": "merge_safe",
            "reviewed_sha": self.head,
            "findings": [_nit(99)] if nit else [],
        }
        return envelope

    def recorded(self, envelope: dict[str, object]) -> TaskAttempt:
        attempt = record_result_envelope(self.reviewing_task(), envelope, phase="reviewing")
        self.ticket.refresh_from_db()
        return attempt


class TestAReviewIsReadTheSameWayWhereItIsStoredAndWhereItCounts(_ATestedTicket):
    def test_a_nit_named_after_the_last_round_leaves_the_review_passed_with_its_proof(self) -> None:
        self.nit_rounds(max_phase_iterations(self.ticket, "reviewing"))

        attempt = self.recorded(self.returned(nit=True, proof=PROOF))

        assert attempt.error == ""
        assert self.ticket.state == Ticket.State.SELF_REVIEWED
        assert recorded_anti_vacuity_attestation(self.ticket, self.head)["proven_tests"] == PROOF["proven_tests"]

    def test_a_nit_with_a_round_left_goes_to_the_coder_and_attests_nothing(self) -> None:
        self.nit_rounds(max_phase_iterations(self.ticket, "reviewing") - 1)

        attempt = self.recorded(self.returned(nit=True, proof=PROOF))

        assert attempt.error == ""
        assert self.ticket.state == Ticket.State.TESTED
        assert self.ticket.tasks.filter(phase="coding", parent_task=attempt.task).exists()
        assert recorded_anti_vacuity_attestation(self.ticket, self.head) == {}


class TestAProofTheNextStepNeedsIsAskedFor(_ATestedTicket):
    def test_a_passing_review_without_its_proof_is_refused_naming_the_block(self) -> None:
        attempt = self.recorded(self.returned())

        assert attempt.error.startswith(ANTI_VACUITY_REFUSAL_PREFIX)
        assert Task.objects.get(pk=attempt.task_id).status == Task.Status.FAILED
        assert self.ticket.state == Ticket.State.TESTED

    def test_a_review_that_goes_back_to_the_coder_owes_none(self) -> None:
        assert self.recorded(self.returned(nit=True)).error == ""


class TestACompletionTheTicketRefuses(_ATestedTicket):
    def test_the_run_fails_at_once_with_the_reason_and_holds_no_claim(self) -> None:
        task = self.reviewing_task()

        def ends(run: Task, **_kwargs: object) -> TaskAttempt:
            return record_result_envelope(run, self.returned(proof=PROOF), phase="reviewing")

        with (
            patch("teatree.core.agent_runner.get_agent_runner", return_value=ends),
            patch.object(Ticket, "record_review_context"),
            pytest.raises(TransitionConditionsUnmet),
        ):
            _run_agent(task, "reviewing")

        task = Task.objects.get(pk=task.pk)
        error = task.attempts.latest("pk").error
        assert task.status == Task.Status.FAILED
        assert "_review_context_satisfied" in error
        assert "lease lost" not in error
