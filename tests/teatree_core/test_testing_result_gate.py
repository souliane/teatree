"""A testing task advances its ticket only on a result that records a passing run.

A result that records none is refused before it is recorded, by the one judge both recording doors ask,
so its own task is corrected (in the open session, then once by the sweep) and no second testing task
is created. A completion that bypassed the recorder keeps the ticket coded and raises the question once.
"""

import ast
from pathlib import Path

import pytest

import teatree
from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.modelkit.task_failure_taxonomy import HALT_STAMP, FailureKind, classify_failure
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models import task_testing_gate as gate
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.repeat_failure import TRIAGE_MARKER
from teatree.loop.transient_requeue import requeue_transient_failed
from tests._merge_chain_fixtures import planned_ticket

PASSED = {"name": "tests/test_a.py::test_a", "passed": True}
FAILED = {"name": "tests/test_b.py::test_b", "passed": False, "error": "NOT VERIFIED: no database in this slot"}


def _testing_task(
    result: dict[str, object], *, ticket: Ticket | None = None, parent: Task | None = None, planned: bool = True
) -> Task:
    ticket = ticket or planned_ticket(Ticket.State.CODED, planned=planned)
    task = Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket, agent_id="tester"),
        phase="testing",
        status=Task.Status.COMPLETED,
        parent_task=parent,
    )
    TaskAttempt.objects.create(task=task, exit_code=0, result=result)
    return task


REFUSED_ENVELOPE = {"summary": "one test fails", "tests_run": [PASSED, FAILED]}


def _claimed_testing_task(ticket: Ticket | None = None) -> Task:
    ticket = ticket or planned_ticket(Ticket.State.CODED)
    task = Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="tester"), phase="testing"
    )
    task.claim(claimed_by="loop-slot")
    return task


@pytest.mark.django_db
class TestTheTestingResultDecidesWhetherTheTicketAdvances:
    @pytest.mark.parametrize(
        "result",
        [
            {"tests_run": [PASSED]},
            {"tests_run": [PASSED, {**PASSED, "name": "tests/test_c.py::test_c"}], "tests_failed": 0},
            {"tests_passed": 3},
            {"tests_passed": 3, "tests_run": [PASSED]},
            {
                "tests_run": [PASSED, {**PASSED, "name": "eslint on changed files"}],
                "tests_passed": ["the container specs", "eslint on changed files"],
                "tests_failed": ["lint ran out of memory, replaced by a lint of the changed files"],
            },
        ],
        ids=[
            "one passing run",
            "all runs passing",
            "a passing count alone",
            "a count and a run",
            "passing runs beside a note where the failed count belongs",
        ],
    )
    def test_a_result_with_a_passing_run_and_no_failure_moves_the_ticket_to_tested(
        self, result: dict[str, object]
    ) -> None:
        task = _testing_task(result)

        assert task._apply_phase_transition() is True

        task.ticket.refresh_from_db()
        assert task.ticket.state == Ticket.State.TESTED
        assert task.ticket.extra["tests_passed"] is True

    @pytest.mark.parametrize(
        ("result", "gap"),
        [
            ({"tests_run": [FAILED]}, "tests/test_b.py::test_b"),
            ({"tests_run": [PASSED, FAILED]}, "1 tests_run entries are not passed: true"),
            ({"tests_run": [PASSED], "tests_failed": 2}, "tests_failed is 2"),
            ({"tests_run": [{"name": "tests/test_a.py::test_a"}]}, "tests/test_a.py::test_a"),
            ({"tests_run": []}, "no entry in tests_run"),
            ({"tests_passed": 0}, "no entry in tests_run"),
            ({"tests_passed": True}, "no entry in tests_run"),
            ({"summary": "NOT VERIFIED: nothing ran"}, "no entry in tests_run"),
            ({}, "no entry in tests_run"),
            (
                {"tests_run": [PASSED, FAILED], "tests_failed": [{"name": "tests/test_b.py", "reason": "no database"}]},
                "1 tests_run entries are not passed: true",
            ),
            ({"tests_run": {"passed": True}}, "tests_run is a dict"),
            ({"tests_run": {"passed": True}, "tests_passed": 3}, "tests_run is a dict"),
            ({"tests_run": "all green"}, "tests_run is a str"),
        ],
        ids=[
            "a failed run",
            "a failed run beside a passing one",
            "a failed count",
            "a run with no verdict",
            "no runs",
            "a zero count",
            "a boolean count",
            "no test fields at all",
            "an empty result",
            "a failed run beside failure notes where the failed count belongs",
            "a single run object instead of a list",
            "a run object beside a passing count",
            "runs given as text",
        ],
    )
    def test_a_refused_result_is_named_by_the_one_judge_with_its_gap(self, result: dict[str, object], gap: str) -> None:
        task = _claimed_testing_task()

        refusal = gate.refused_testing_result(task, result)

        assert refusal.startswith("recording refused: the testing result records no passing run")
        assert gap in refusal
        assert classify_failure(refusal) == FailureKind.RECORDING_REFUSED

    def test_the_refusal_asks_for_the_run_at_the_merge_base_and_leaves_no_failure_out_of_tests_run(self) -> None:
        refusal = gate.refused_testing_result(_claimed_testing_task(), {"tests_run": [FAILED]})

        assert "fails the same way on the base branch stays in tests_run as passed: false" in refusal
        assert "merge_base_passed" in refusal
        assert "this slot cannot run stays in tests_run as passed: false" in refusal

    def test_a_run_name_that_reads_like_another_failure_does_not_rename_the_refusal(self) -> None:
        named = {"name": "capability_missing: deadlock detected", "passed": False}

        refusal = gate.refused_testing_result(_claimed_testing_task(), {"tests_run": [named]})

        assert classify_failure(refusal) == FailureKind.RECORDING_REFUSED

    @pytest.mark.parametrize(
        "result",
        [
            {"tests_run": [PASSED]},
            {"tests_run": [FAILED], "recording_source": "hand"},
            {"tests_run": [FAILED], "needs_user_input": True},
        ],
        ids=["a passing run", "a result recorded by hand", "a question for a person"],
    )
    def test_the_judge_refuses_nothing_the_gate_lets_through(self, result: dict[str, object]) -> None:
        assert gate.refused_testing_result(_claimed_testing_task(), result) == ""

    def test_the_judge_leaves_other_phases_and_other_ticket_states_alone(self) -> None:
        coding = _claimed_testing_task()
        coding.phase = "coding"
        tested = _claimed_testing_task(planned_ticket(Ticket.State.TESTED))

        assert gate.refused_testing_result(coding, {"tests_run": [FAILED]}) == ""
        assert gate.refused_testing_result(tested, {"tests_run": [FAILED]}) == ""


@pytest.mark.django_db
class TestARefusedTestingResultIsCorrectedOnItsOwnTask:
    def test_the_recorder_refuses_it_and_no_other_task_is_created(self) -> None:
        task = _claimed_testing_task()

        attempt = record_result_envelope(task, REFUSED_ENVELOPE, phase="testing")

        task.refresh_from_db()
        task.ticket.refresh_from_db()
        assert "the testing result records no passing run" in attempt.error
        assert "tests/test_b.py::test_b" in attempt.error
        assert task.status == Task.Status.FAILED
        assert task.failure_kind == FailureKind.RECORDING_REFUSED
        assert task.ticket.state == Ticket.State.CODED
        assert list(Task.objects.filter(ticket=task.ticket)) == [task]
        assert not DeferredQuestion.objects.exists()

    def test_the_sweep_reopens_the_same_task_once_then_stops_it_with_no_second_testing_task_and_one_triage(
        self, django_capture_on_commit_callbacks
    ) -> None:
        task = _claimed_testing_task()
        with django_capture_on_commit_callbacks(execute=True):
            record_result_envelope(task, REFUSED_ENVELOPE, phase="testing")

        assert requeue_transient_failed() == 1

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert "the testing result records no passing run" in task.execution_reason
        task.claim(claimed_by="loop-slot")
        with django_capture_on_commit_callbacks(execute=True):
            record_result_envelope(task, REFUSED_ENVELOPE, phase="testing")

        assert requeue_transient_failed() == 0

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert HALT_STAMP in task.execution_reason
        others = Task.objects.filter(ticket=task.ticket).exclude(pk=task.pk)
        assert [(other.phase, other.execution_reason.startswith(TRIAGE_MARKER)) for other in others] == [
            ("debugging", True)
        ]

    def test_a_corrected_result_moves_the_ticket_to_tested(self) -> None:
        task = _claimed_testing_task()
        record_result_envelope(task, REFUSED_ENVELOPE, phase="testing")
        requeue_transient_failed()
        task.refresh_from_db()
        task.claim(claimed_by="loop-slot")

        attempt = record_result_envelope(task, {"summary": "green", "tests_run": [PASSED]}, phase="testing")

        task.ticket.refresh_from_db()
        assert attempt.error == ""
        assert task.ticket.state == Ticket.State.TESTED


@pytest.mark.django_db
class TestACompletionThatBypassedTheRecorder:
    def test_it_keeps_the_ticket_coded_and_raises_the_question_once_with_no_task(self) -> None:
        task = _testing_task({"tests_run": [FAILED]})

        assert task._apply_phase_transition() is False
        assert task._apply_phase_transition() is False

        task.ticket.refresh_from_db()
        assert task.ticket.state == Ticket.State.CODED
        assert list(Task.objects.filter(ticket=task.ticket)) == [task]
        question = DeferredQuestion.objects.get()
        assert "the testing result records no passing run" in question.question
        assert "tests/test_b.py::test_b" in question.question

    def test_a_passing_run_recorded_by_hand_advances_the_ticket(self) -> None:
        task = _testing_task({"recording_source": "hand", "tests_run": [PASSED]})

        assert task._apply_phase_transition() is True

        task.ticket.refresh_from_db()
        assert task.ticket.state == Ticket.State.TESTED

    @pytest.mark.parametrize("recorded", ["by hand", "without an attempt"])
    def test_a_completed_task_without_run_evidence_keeps_the_ticket_coded(self, recorded: str) -> None:
        task = _testing_task({"recording_source": "hand"})
        if recorded == "without an attempt":
            task.attempts.all().delete()

        assert task._apply_phase_transition() is False

        task.ticket.refresh_from_db()
        assert task.ticket.state == Ticket.State.CODED
        assert task.ticket.extra.get("tests_passed") is None
        assert "no entry in tests_run and no positive tests_passed count" in DeferredQuestion.objects.get().question


_SRC = Path(teatree.__file__).parent
#: The only places that may create a testing task: the transitions and the next-step seams. A refusal is not one.
_TESTING_MINTS = {
    "core/factory/ticket_next_step.py",
    "core/models/ticket.py",
    "core/models/ticket_e2e_route.py",
    "started_tickets/phases.py",
}
#: The two recording doors and the completion gate ask the one judge; nothing else decides.
_JUDGE_CALLERS = {"agents/attempt_recorder.py", "core/deterministic_phases.py", "core/models/task_testing_gate.py"}


def _modules_calling(name: str) -> set[str]:
    found = set()
    for path in _SRC.rglob("*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            target = node.func if isinstance(node, ast.Call) else None
            called = target.attr if isinstance(target, ast.Attribute) else getattr(target, "id", "")
            if called == name:
                found.add(path.relative_to(_SRC).as_posix())
    return found


class TestARefusedTestingResultHasOnePath:
    def test_no_refusal_path_creates_a_testing_task(self) -> None:
        assert _modules_calling("schedule_testing") == _TESTING_MINTS

    def test_only_the_recording_doors_and_the_gate_ask_the_judge(self) -> None:
        assert _modules_calling("refused_testing_result") == _JUDGE_CALLERS

    def test_the_gap_namer_has_no_caller_outside_the_judge(self) -> None:
        assert _modules_calling("gaps_in_testing_result") == {"core/models/task_testing_gate.py"}
