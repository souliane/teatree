"""A halt is investigated once and then asked; only an admin's answer restarts the work or the attempt count."""

import ast
import datetime as dt
from pathlib import Path
from unittest.mock import patch

import pytest

import teatree.started_tickets as started_tickets_package
from teatree.core.modelkit.task_failure_taxonomy import CANCELLED_PREFIX, FailureKind
from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.started_tickets import asks, ladder, recovery
from teatree.started_tickets import sweep as sweep_module
from teatree.started_tickets import verdict as verdict_module
from teatree.started_tickets.recovery import RECOVERY_KEY
from teatree.started_tickets.rounds import Rounds
from teatree.started_tickets.sweep import sweep
from teatree.started_tickets.verdict import Anchor
from tests.teatree_started_tickets.test_started_tickets import (
    _DEFECT,
    _HEAD,
    _failed,
    _forge_says,
    _outcome_of,
    _owner_questions,
    _pending,
    _reviewer,
    _started,
)
from tests.teatree_started_tickets.test_started_tickets_investigation import _cards, _finish, _investigation
from tests.teatree_started_tickets.test_started_tickets_plan_once import _halt

_PACKAGE = Path(started_tickets_package.__file__).parent
_SDK_TIMEOUT = "control request timeout: the SDK did not answer within 600 seconds"


def _work_tasks(ticket: Ticket) -> list[str]:
    return sorted(ticket.tasks.filter(phase__in=("planning", "coding")).values_list("phase", flat=True))


def _cancel(ticket: Ticket) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id="coding")
    task = Task.objects.create(
        ticket=ticket,
        session=session,
        phase="coding",
        status=Task.Status.FAILED,
        failure_reason=f"{CANCELLED_PREFIX}by the scheduler",
        failure_kind=FailureKind.CANCELLED,
    )
    TaskAttempt.objects.create(
        task=task,
        ended_at=dt.datetime.now(dt.UTC),
        exit_code=1,
        error=task.failure_reason,
        result={"cancel_source": "system"},
    )
    return task


def _after_cooldown(ticket: Ticket, cause: str) -> sweep_module.Outcome:
    """Operational recovery acts once its cooldown has passed; read the outcome just after it."""
    _outcome_of(ticket)
    ticket.refresh_from_db()
    after = dt.datetime.fromisoformat(ticket.extra[RECOVERY_KEY][cause]["after"])
    with patch("django.utils.timezone.now", return_value=after + dt.timedelta(seconds=1)):
        return _outcome_of(ticket)


def _receiver(callee: ast.expr) -> str:
    """``Anchor`` for ``Anchor.write(...)``, ``Rounds`` for ``Rounds.of(...).reset()``, else ``""``."""
    value = getattr(callee, "value", None)
    if isinstance(value, ast.Call):
        value = getattr(value.func, "value", None)
    return value.id if isinstance(value, ast.Name) else ""


def _calls(name: str, *, receiver: str = "") -> dict[str, set[str]]:
    """For every module of the package, the functions whose body calls *name* (on *receiver* when given)."""
    found: dict[str, set[str]] = {}
    for path in sorted(_PACKAGE.glob("*.py")):
        tree = ast.parse(path.read_text())
        for function in ast.walk(tree):
            if not isinstance(function, ast.FunctionDef):
                continue
            for node in ast.walk(function):
                if not isinstance(node, ast.Call):
                    continue
                callee = node.func
                called = callee.id if isinstance(callee, ast.Name) else getattr(callee, "attr", "")
                if called == name and (not receiver or _receiver(callee) == receiver):
                    found.setdefault(path.stem, set()).add(function.name)
    return found


def test_rework_and_replanning_are_reached_only_from_an_admin_answer() -> None:
    assert _calls("_repair") == {}
    assert _calls("recode") == {}
    assert _calls("_replan") == {"ladder": {"apply_answer"}}
    assert _calls("rework") == {"ladder": {"_replan"}}


def test_only_an_admin_answer_restarts_the_attempt_count() -> None:
    assert _calls("write", receiver="Anchor") == {"ladder": {"apply_answer"}}
    assert _calls("reset", receiver="Rounds") == {"ladder": {"apply_answer"}}


def _person_cancel(ticket: Ticket) -> DeferredQuestion:
    task = _cancel(ticket)
    TaskAttempt.objects.filter(task=task).update(result={"cancel_source": "owner"})
    sweep()
    [card] = DeferredQuestion.pending().filter(dedupe_marker__startswith=f"factory-ask:{ticket.pk}:cancel:")
    return card


class TestStartedTicketsHaltOrder:
    @pytest.mark.django_db
    def test_a_content_halt_investigates_once_then_asks_and_never_reworks(self) -> None:
        ticket = _started(5761, state=Ticket.State.CODED)
        _halt(ticket, Ticket.State.CODED, "testing")

        assert [task.phase for task in _pending(ticket)] == ["debugging"]
        assert _owner_questions() == []
        _finish(_investigation(ticket))

        sweep()
        sweep()

        ticket.refresh_from_db()
        [card] = _cards(ticket)
        assert card.is_pending
        assert ticket.state == Ticket.State.CODED
        assert _pending(ticket) == []
        assert _work_tasks(ticket) == []
        assert ticket.tasks.filter(phase="debugging").count() == 1

    @pytest.mark.django_db
    def test_the_investigation_does_not_restart_the_attempt_count(self) -> None:
        ticket = _started(5762, state=Ticket.State.CODED)

        _halt(ticket, Ticket.State.CODED, "testing")

        assert [task.phase for task in _pending(ticket)] == ["debugging"]
        assert Anchor.read(ticket) is None

    @pytest.mark.django_db
    def test_a_core_repair_halt_is_investigated_not_sent_back_to_coding(self) -> None:
        ticket = _started(5763, state=Ticket.State.TESTED)
        failed = _failed(ticket, "reviewing", hours_ago=0)
        DeferredQuestion.record(
            _DEFECT, dedupe_marker=f"repair-cap:{ticket.pk}:reviewing", task_session=failed.session, parked_task=failed
        )

        sweep()

        assert [task.phase for task in _pending(ticket)] == ["debugging"]
        assert _work_tasks(ticket) == []

    @pytest.mark.django_db
    def test_a_halt_that_says_nothing_about_the_work_re_runs_its_phase_once_then_investigates(self) -> None:
        ticket = _started(5764, state=Ticket.State.TESTED)
        for _ in range(5):
            _failed(ticket, "reviewing", hours_ago=0, error=_SDK_TIMEOUT)

        sweep()

        [rerun] = _pending(ticket)
        assert rerun.phase == "reviewing"
        Task.objects.filter(pk=rerun.pk).update(status=Task.Status.FAILED)
        TaskAttempt.objects.create(task=rerun, ended_at=dt.datetime.now(dt.UTC), exit_code=1, error=_SDK_TIMEOUT)

        sweep()

        assert [task.phase for task in _pending(ticket)] == ["debugging"]
        assert ticket.tasks.filter(phase="reviewing").count() == 6
        assert _work_tasks(ticket) == []

    @pytest.mark.django_db
    def test_coding_is_never_re_run_automatically(self) -> None:
        ticket = _started(5765, state=Ticket.State.PLAN_RECORDED)
        for _ in range(5):
            _failed(ticket, "coding", hours_ago=0, error=_SDK_TIMEOUT)

        sweep()

        assert [task.phase for task in _pending(ticket)] == ["debugging"]
        assert ticket.tasks.filter(phase="coding").count() == 5

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("via", "reply"),
        [
            pytest.param(DeferredQuestion.ResolvedVia.POLICY, "rework", id="a-policy-default"),
            pytest.param(
                DeferredQuestion.ResolvedVia.SLACK, "why is this still failing?", id="picked-from-other-words"
            ),
        ],
    )
    def test_a_rework_answer_nobody_typed_schedules_nothing(self, via: str, reply: str) -> None:
        ticket = _started(5766, state=Ticket.State.CODED)
        question = asks.record_ask(ticket, asks.AskKind.HALT, anchor_pk=0, problem=_DEFECT, now=dt.datetime.now(dt.UTC))
        question.apply_answer(reply, resolved_via=via)

        action = ladder.apply_answer(ticket, f"rework: {reply}", phase="testing", source=question)

        ticket.refresh_from_db()
        assert action.startswith("none:")
        assert _pending(ticket) == []
        assert ticket.state == Ticket.State.CODED
        assert Anchor.read(ticket) is None

    @pytest.mark.django_db
    def test_an_admin_rework_answer_still_replans_and_restarts_the_count(self) -> None:
        ticket = _started(5767, state=Ticket.State.CODED)
        question = asks.record_ask(ticket, asks.AskKind.HALT, anchor_pk=0, problem=_DEFECT, now=dt.datetime.now(dt.UTC))
        question.apply_answer("rework: split the migration", resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        sweep()

        ticket.refresh_from_db()
        [planning] = _pending(ticket)
        assert planning.phase == "planning"
        assert Anchor.read(ticket).via == "answer:rework"

    @pytest.mark.django_db
    def test_a_system_cancel_is_resumed_once_then_parked(self) -> None:
        ticket = _started(5768, state=Ticket.State.PLAN_RECORDED)
        _cancel(ticket)

        sweep()

        ticket.refresh_from_db()
        [resumed] = _pending(ticket)
        assert Anchor.read(ticket) is None
        cancelled = ticket.tasks.filter(status=Task.Status.FAILED).get()
        assert not Rounds.of(ticket, "coding").contains(cancelled.pk)
        Task.objects.filter(pk=resumed.pk).delete()
        _cancel(ticket)

        outcome = _outcome_of(ticket)

        ticket.refresh_from_db()
        assert outcome.action.startswith("parked")
        assert _pending(ticket) == []
        assert ticket.extra[RECOVERY_KEY]["cancel"]["parked"] is True

    @pytest.mark.django_db
    def test_an_operational_failure_that_left_work_to_judge_parks_without_a_re_run(self) -> None:
        ticket = _started(5769, state=Ticket.State.TESTED)
        _failed(ticket, "reviewing", hours_ago=0, error="gate refused: the review note could not be recorded")

        outcome = _after_cooldown(ticket, "gate")

        ticket.refresh_from_db()
        assert outcome.action.startswith("parked")
        assert _pending(ticket) == []
        assert _work_tasks(ticket) == []

    @pytest.mark.django_db
    def test_an_operational_failure_that_produced_nothing_re_runs_once_then_parks(self) -> None:
        ticket = _started(5770, state=Ticket.State.TESTED)
        failure = "provision_failed: the sandbox could not be provisioned"
        _failed(ticket, "reviewing", hours_ago=0, error=failure)

        first = _after_cooldown(ticket, "provisioning")
        [rerun] = _pending(ticket)
        Task.objects.filter(pk=rerun.pk).update(status=Task.Status.FAILED)
        TaskAttempt.objects.create(task=rerun, ended_at=dt.datetime.now(dt.UTC), exit_code=1, error=failure)
        second = _after_cooldown(ticket, "provisioning")

        assert first.action.startswith("retrying reviewing")
        assert second.action.startswith("parked")
        assert _pending(ticket) == []
        assert _work_tasks(ticket) == []

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "result",
        [
            pytest.param({"summary": "push failed: could not push the branch"}, id="its-summary"),
            pytest.param(
                {"needs_user_input": True, "user_input_reason": "push failed: could not push the branch"},
                id="its-question",
            ),
        ],
    )
    def test_words_the_debugging_task_wrote_are_shown_fenced_and_never_classified(self, result: dict) -> None:
        ticket = _started(5771, state=Ticket.State.CODED)
        _halt(ticket, Ticket.State.CODED, "testing")
        _finish(_investigation(ticket), result=result)

        sweep()
        sweep()

        ticket.refresh_from_db()
        [card] = _cards(ticket)
        verdict = verdict_module.classify(ticket, verdict_module.Context.build())
        assert card.is_pending
        assert (verdict.kind, verdict.on_person) == (verdict_module.Kind.WAITING, True)
        assert RECOVERY_KEY not in ticket.extra
        assert recovery.owner_question_problems(card) == []
        assert "push failed" not in card.evidence["failure"]
        assert "push failed: could not push the branch" in card.evidence["quoted"]
        assert "debugging task report" in card.evidence["quoted"]

    @pytest.mark.django_db
    def test_operational_recovery_never_re_runs_coding(self) -> None:
        ticket = _started(5772, state=Ticket.State.PLAN_RECORDED)
        _failed(ticket, "coding", hours_ago=0, error="provision_failed: the sandbox could not be provisioned")

        outcome = _after_cooldown(ticket, "provisioning")

        assert outcome.action.startswith("parked")
        assert ticket.tasks.filter(phase="coding").count() == 1
        assert _pending(ticket) == []

    @pytest.mark.django_db
    def test_a_debugging_attempt_never_decides_that_a_phase_left_nothing_to_judge(self) -> None:
        ticket = _started(5773, state=Ticket.State.TESTED)
        _failed(ticket, "reviewing", hours_ago=1, error="gate refused: the review note could not be recorded")
        _failed(ticket, "debugging", hours_ago=0, error="provision_failed: the sandbox could not be provisioned")

        outcome = _after_cooldown(ticket, "provisioning")

        assert outcome.action.startswith("parked")
        assert ticket.tasks.filter(phase="reviewing").count() == 1
        assert _pending(ticket) == []

    @pytest.mark.django_db
    def test_a_reviewer_halt_parks_internally_since_a_colleagues_review_is_never_asked(self) -> None:
        ticket = _reviewer(5774, reviewed_sha=_HEAD)
        failed = _failed(ticket, "reviewing", hours_ago=0)
        DeferredQuestion.record(
            _DEFECT, dedupe_marker=f"repair-cap:{ticket.pk}:reviewing", task_session=failed.session, parked_task=failed
        )

        with _forge_says("open"):
            outcome = _outcome_of(ticket)

        assert outcome.action.startswith("parked"), outcome.action
        assert _pending(ticket) == []
        assert _owner_questions() == []

    @pytest.mark.django_db
    def test_a_person_cancel_card_recommends_resuming_and_the_card_is_chased_not_defaulted(self) -> None:
        ticket = _started(5775, state=Ticket.State.PLAN_RECORDED)
        card = _person_cancel(ticket)
        assert card.evidence[asks.RECOMMENDED_KEY] == asks.Answer.RESUME.value
        assert "I bump this card until you answer" in card.evidence["if_unanswered"]

        sweep()
        sweep()

        ticket.refresh_from_db()
        assert _pending(ticket) == []
        assert DeferredQuestion.pending().filter(pk=card.pk).exists()
        verdict = verdict_module.classify(ticket, verdict_module.Context.build())
        assert (verdict.kind, verdict.on_person) == (verdict_module.Kind.WAITING, True)
        assert Anchor.read(ticket) is None

    @pytest.mark.django_db
    def test_an_admin_resume_tap_on_a_cancel_card_resumes_and_counts_as_an_admin_answer(self) -> None:
        ticket = _started(5776, state=Ticket.State.PLAN_RECORDED)
        card = _person_cancel(ticket)

        card.apply_answer("resume", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        sweep()

        ticket.refresh_from_db()
        assert [task.phase for task in _pending(ticket)] == ["coding"]
        assert Anchor.read(ticket).via == "answer:resume"
