from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.models import PlanArtifact, Session, Task, Ticket
from teatree.core.models.fix_record_types import FIX_RECORD_FIELDS
from teatree.core.models.types import AdequacySection, PlanAdequacy

_ADEQUACY = PlanAdequacy(
    design=AdequacySection(content="drop the failing-run refusals"),
    integration_seams=AdequacySection(none_reason="the recorder and two gates only"),
    edge_cases=AdequacySection(none_reason="no edge cases"),
    test_strategy=AdequacySection(content="drive the recorder and the FSM"),
    acceptance_criteria=AdequacySection(none_reason="the fixture declares none"),
)


def _fix_ticket(state: str = Ticket.State.WORK_STARTED) -> Ticket:
    return Ticket.objects.create(overlay="example", role=Ticket.Role.AUTHOR, kind=Ticket.Kind.FIX, state=state)


def _task(ticket: Ticket, phase: str) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    return Task.objects.create(ticket=ticket, session=session, phase=phase)


def _claimed(ticket: Ticket, phase: str) -> Task:
    task = _task(ticket, phase)
    task.claim(claimed_by="loop-slot")
    return task


def _envelope(phase: str) -> dict[str, object]:
    if phase == "coding":
        return {"summary": "fixed it", "files_modified": [{"path": "a.py", "action": "modified"}]}
    return {"summary": "tested it", "tests_run": [{"name": "a", "passed": True}], "tests_passed": 1, "tests_failed": 0}


class TestAFixWithNoReproIsNeverRefusedByTheRecorder(TestCase):
    def test_the_coding_attempt_of_a_fix_with_no_repro_is_recorded_as_completed(self) -> None:
        task = _claimed(_fix_ticket(), "coding")
        record_result_envelope(task, _envelope("coding"), phase="coding")
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED, task.attempts.last().error

    def test_the_testing_attempt_of_a_fix_with_no_repro_is_recorded_as_completed(self) -> None:
        task = _claimed(_fix_ticket(Ticket.State.CODED), "testing")
        record_result_envelope(task, _envelope("testing"), phase="testing")
        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED, task.attempts.last().error


class TestAFixWithNoReproPassesTheTransitionGates(TestCase):
    def test_the_fix_walks_code_test_and_ship_to_the_merge_gate(self) -> None:
        ticket = _fix_ticket(Ticket.State.PLAN_RECORDED)
        ticket.record_fix_record(dict.fromkeys(FIX_RECORD_FIELDS, "recorded"))
        PlanArtifact.record(
            ticket=ticket, plan_text="drop the refusals", recorded_by="tests", base_sha="c" * 40, adequacy=_ADEQUACY
        )
        ticket.code()
        ticket.test(passed=True)
        ticket.reconcile_reviewed()  # review() needs a completed review task; the gates sit either side of it
        ticket.ship()
        ticket.save()
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PR_OPENED
