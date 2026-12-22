"""A refused owner stop never discards the finished work behind it, and never reaches the owner as refused."""

import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.prompt import build_task_prompt
from teatree.core.modelkit.task_failure_taxonomy import OWNER_STOP_REFUSAL_PREFIX
from teatree.core.models import DeferredQuestion, DeferredQuestionAudit, Session, Task, Ticket, Worktree
from teatree.core.models.e2e_mandatory_run import E2eMandatoryRun
from teatree.core.notify_question_drains import (
    drain_deferred_questions,
    drain_unmirrored_deferred_questions,
    reask_escalated_questions,
)
from tests._git_repo import make_git_repo, run_git
from tests._owner_channel import OWNER_CARD, admin_channel_set, owner_stop
from tests.factories import planned_ticket

SHORTHAND_QUESTION = "Should the factory rotate the deploy token for Ticket 5273?"
OVER_LONG_QUESTION = f"Should the factory {'really ' * 30}rotate the deploy token?"
FINISHED = {"summary": "fix committed", "files_modified": [{"path": "src/app.py", "action": "modified"}]}


def _backend() -> MagicMock:
    backend = MagicMock()
    backend.open_dm.return_value = "D0DEMOOWNER"
    backend.post_message.return_value = {"ok": True, "ts": "1800000000.000100"}
    backend.get_permalink.return_value = "https://acme.slack.example/archives/D0DEMOOWNER/p1800000000000100"
    return backend


def _every_drain(backend: MagicMock) -> None:
    drain_unmirrored_deferred_questions(user_id="U0DEMOOWNER", backend=backend)
    drain_deferred_questions(user_id="U0DEMOOWNER", backend=backend)
    reask_escalated_questions(user_id="U0DEMOOWNER", backend=backend)


class _CodingRun(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
        session = Session.objects.create(ticket=self.ticket, agent_id="coding")
        self.task = Task.objects.create(ticket=self.ticket, session=session, phase="coding")
        self.task.claim(claimed_by="loop-slot")

    def _refused_stop_after_finished_work(self, question: str) -> object:
        return record_result_envelope(self.task, owner_stop(question) | FINISHED, phase="coding")


class TestARefusedStopKeepsTheFinishedWork(_CodingRun):
    def test_a_refused_stop_completes_the_task_and_queues_the_next_phase(self) -> None:
        for question in (SHORTHAND_QUESTION, OVER_LONG_QUESTION):
            with self.subTest(question=question[:30]):
                self.setUp()
                attempt = self._refused_stop_after_finished_work(question)

                self.task.refresh_from_db()
                assert attempt.error == ""
                assert self.task.status == Task.Status.COMPLETED
                assert self.task.failure_kind == ""
                assert Task.objects.filter(ticket=self.ticket, phase="testing", status=Task.Status.PENDING).exists()
                row = DeferredQuestion.objects.get(parked_task=self.task)
                assert row.audience == DeferredQuestion.Audience.INTERNAL
                assert DeferredQuestionAudit.objects.filter(question=row, action="withheld").exists()
                assert "owner_stop" not in str(attempt.result)

    def test_a_refused_stop_without_finished_work_is_still_a_refusal(self) -> None:
        attempt = record_result_envelope(
            self.task, owner_stop(SHORTHAND_QUESTION) | {"summary": "not done yet"}, phase="coding"
        )

        self.task.refresh_from_db()
        assert attempt.error.startswith(OWNER_STOP_REFUSAL_PREFIX)
        assert self.task.status == Task.Status.FAILED
        assert not DeferredQuestion.objects.exists()


class TestTheWithheldMarkerIsScopedPerTicket(TestCase):
    def _refused_stop(self, question: str) -> Task:
        ticket = planned_ticket(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED)
        session = Session.objects.create(ticket=ticket, agent_id="coding")
        task = Task.objects.create(ticket=ticket, session=session, phase="coding")
        task.claim(claimed_by="loop-slot")
        record_result_envelope(task, owner_stop(question) | FINISHED, phase="coding")
        return task

    def test_two_tickets_with_an_identical_withheld_question_each_get_their_own_row(self) -> None:
        # withhold_refused_stop's dedupe_marker names {task.ticket_id} explicitly — drop it
        # and two unrelated tickets' identical refusal text collapse into one withheld row.
        first_task = self._refused_stop(SHORTHAND_QUESTION)
        second_task = self._refused_stop(SHORTHAND_QUESTION)

        first_row = DeferredQuestion.objects.get(parked_task=first_task)
        second_row = DeferredQuestion.objects.get(parked_task=second_task)

        assert first_row.pk != second_row.pk
        assert first_row.dedupe_marker != second_row.dedupe_marker


class TestTheRefusedTextNeverReachesTheOwner(_CodingRun):
    def test_no_drain_posts_the_refused_question(self) -> None:
        self._refused_stop_after_finished_work(SHORTHAND_QUESTION)
        withheld = DeferredQuestion.objects.get(parked_task=self.task)
        backend = _backend()

        _every_drain(backend)

        backend.post_message.assert_not_called()
        assert withheld.is_pending

    def test_the_next_phase_prompt_names_the_withheld_stop_and_asks_for_a_plain_rewrite(self) -> None:
        self._refused_stop_after_finished_work(SHORTHAND_QUESTION)
        testing = Task.objects.get(ticket=self.ticket, phase="testing")

        prompt = build_task_prompt(testing)

        assert "was withheld" in prompt
        assert "internal shorthand" in prompt
        assert "questions record" in prompt

    def test_a_phase_that_did_not_follow_a_withheld_stop_carries_no_such_line(self) -> None:
        other = Task.objects.create(ticket=self.ticket, session=self.task.session, phase="testing")

        assert "was withheld" not in build_task_prompt(other)

    def test_a_valid_rewrite_under_the_same_marker_posts_once_with_only_the_rewritten_text(self) -> None:
        self._refused_stop_after_finished_work(SHORTHAND_QUESTION)
        withheld = DeferredQuestion.objects.get(parked_task=self.task)

        rewritten = DeferredQuestion.record(
            "Should the factory rotate the deploy token?",
            card=OWNER_CARD,
            composed=True,
            dedupe_marker=withheld.dedupe_marker,
        )
        backend = _backend()

        with admin_channel_set():
            drain_unmirrored_deferred_questions(user_id="U0DEMOOWNER", backend=backend)

        backend.post_message.assert_called_once()
        posted = backend.post_message.call_args.kwargs["text"]
        assert "rotate the deploy token" in posted
        assert "5273" not in posted
        rewritten.refresh_from_db()
        assert rewritten.parked_task_id == self.task.pk
        assert rewritten.audience == DeferredQuestion.Audience.ADMIN_QUESTION


class TestACoordinatorsAnswerIsNotLostWithItsRefusedCard(TestCase):
    """The owner always gets the plain answer; only the card the checks refused is withheld."""

    def setUp(self) -> None:
        ticket = Ticket.objects.create(
            overlay="t3-teatree", state=Ticket.State.NOT_STARTED, short_description="Slack conversations (coordinating)"
        )
        session = Session.objects.create(ticket=ticket, agent_id="coordinating")
        self.task = Task.objects.create(ticket=ticket, session=session, phase="coordinating")
        self.task.claim(claimed_by="loop-slot")

    def _run(self, envelope: dict[str, object], *, phase: str = "coordinating") -> tuple[object, MagicMock]:
        with (
            patch("teatree.agents.reactive_envelope_recorders.post_owner_answer", return_value=True) as post,
            self.captureOnCommitCallbacks(execute=True),
        ):
            return record_result_envelope(self.task, envelope, phase=phase), post

    def test_the_answer_is_delivered_and_the_task_completes_without_the_card(self) -> None:
        answer = {"answer": {"text": "Two tasks are running.", "thread_ref": "1.2"}}

        attempt, post = self._run(answer | owner_stop(SHORTHAND_QUESTION))

        self.task.refresh_from_db()
        assert attempt.error == ""
        assert self.task.status == Task.Status.COMPLETED
        post.assert_called_once()
        assert "Two tasks are running." in post.call_args.args[1]
        assert "owner_stop" not in str(attempt.result)
        row = DeferredQuestion.objects.get(parked_task=self.task)
        assert row.audience == DeferredQuestion.Audience.INTERNAL
        assert DeferredQuestionAudit.objects.filter(question=row, action="withheld").exists()

    def test_a_card_the_checks_accept_is_left_alone(self) -> None:
        answer = {"answer": {"text": "Should I stop it?", "thread_ref": "1.2"}}

        attempt, _post = self._run(answer | owner_stop("Should the factory rotate the deploy token?", "architecture"))

        assert attempt.error == ""
        assert not DeferredQuestion.objects.filter(audience=DeferredQuestion.Audience.INTERNAL).exists()

    def test_a_refused_card_without_an_answer_is_still_a_refusal_the_notice_then_reports(self) -> None:
        attempt, post = self._run(owner_stop(SHORTHAND_QUESTION))

        self.task.refresh_from_db()
        assert attempt.error.startswith(OWNER_STOP_REFUSAL_PREFIX)
        assert self.task.status == Task.Status.FAILED
        post.assert_not_called()

    def test_an_answer_key_on_a_phase_that_delivers_none_does_not_save_the_refused_card(self) -> None:
        self.task.phase = "retro"
        self.task.save(update_fields=["phase"])
        answer = {"answer": {"text": "ran them", "thread_ref": "1.2"}}

        attempt, post = self._run(answer | owner_stop(SHORTHAND_QUESTION), phase="retro")

        assert attempt.error.startswith(OWNER_STOP_REFUSAL_PREFIX)
        post.assert_not_called()


class TestAnE2EResultIsNotLostWithItsRefusedCard(TestCase):
    def test_recorded_tests_survive_without_modified_files_or_required_phase_evidence(self) -> None:
        ticket = planned_ticket(role=Ticket.Role.AUTHOR, state=Ticket.State.CODED)
        session = Session.objects.create(ticket=ticket, agent_id="e2e")
        task = Task.objects.create(ticket=ticket, session=session, phase="e2e")
        task.claim(claimed_by="loop-slot")
        checkout = make_git_repo(Path(self.enterContext(tempfile.TemporaryDirectory())) / "checkout")
        Worktree.objects.create(
            overlay=ticket.overlay, ticket=ticket, repo_path="acme/app", extra={"worktree_path": str(checkout)}
        )
        E2eMandatoryRun.record(
            ticket=ticket, head_sha=run_git(checkout, "rev-parse", "HEAD"), spec="checkout.spec.ts", result="green"
        )
        finished = {
            "summary": "The browser checks passed.",
            "tests_run": [{"name": "checkout completes", "passed": True}],
        }

        attempt = record_result_envelope(task, finished | owner_stop(SHORTHAND_QUESTION), phase="e2e")

        task.refresh_from_db()
        assert attempt.error == ""
        assert task.status == Task.Status.COMPLETED
        assert attempt.result == finished
        row = DeferredQuestion.objects.get(parked_task=task)
        assert row.audience == DeferredQuestion.Audience.INTERNAL
        assert row.question == SHORTHAND_QUESTION
        assert row.audits.filter(action="withheld").exists()
        assert not DeferredQuestion.owner_pending().exists()
