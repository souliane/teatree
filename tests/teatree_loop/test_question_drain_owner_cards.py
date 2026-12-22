from dataclasses import replace
from unittest.mock import patch

from django.db import DatabaseError
from django.test import TestCase

from teatree.core.answering import question_coordinator
from teatree.core.backend_protocols import PrOpenState
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models import PullRequest, Session, Task, Ticket
from teatree.core.models.answer_resumes import resume_as_the_answer_lands
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.errors import TaskMintRefusedError
from teatree.core.overlays.repo_ownership import CORE_OVERLAY_NAME
from teatree.core.question_heal import live_owner_questions
from teatree.core.review.owner_waits import ask_owner_to_approve_post
from teatree.loop.question_drain import drain_pending_questions
from teatree.started_tickets import asks
from tests._owner_channel import owner_card
from tests.factories import planned_ticket

_URL = "https://github.com/example/project/pull/42"
_ABOUT = CardSubject.merge_request(_URL, "Improve the export dialog")


class TestOwnerCardSubjects(TestCase):
    def test_an_unreadable_link_does_not_inherit_the_last_recorded_closure(self) -> None:
        PullRequest.objects.create(
            ticket=Ticket.objects.create(), url=_URL, iid="42", repo="example/project", state=PullRequest.State.CLOSED
        )
        card = DeferredQuestion.record("Publish this change?", card=replace(owner_card(), about=_ABOUT))
        with patch("teatree.backends.loader.pr_open_state", return_value=PrOpenState.UNKNOWN):
            drain_pending_questions([card])
        card.refresh_from_db()
        assert card.is_pending
        with patch("teatree.backends.loader.pr_open_state", return_value=PrOpenState.CLOSED):
            assert drain_pending_questions([card]).drained == 1

    def test_two_producers_share_one_decision_and_both_waiters_receive_the_answer(self) -> None:
        ticket = planned_ticket(short_description="Set the export format")
        tasks = [
            Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)
            for phase in ("coding", "testing")
        ]
        card = replace(owner_card(), about=_ABOUT)
        first, second = [
            DeferredQuestion.record(
                "Should we include the export date?",
                card=card,
                dedupe_marker=f"producer:{index}",
                task_session=task.session,
                parked_task=task,
                session_id=f"session-{index}",
                run_id=f"run-{index}",
                tool_use_id=f"tool-{index}",
                generation=index,
            )
            for index, task in enumerate(tasks)
        ]
        assert drain_pending_questions([first, second]).folded == 1
        assert list(DeferredQuestion.owner_pending()) == [first]
        answered = first.apply_answer("Yes", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        assert answered is not None
        resume_as_the_answer_lands(answered, answer=answered.answer_text)
        drain_pending_questions()
        second.refresh_from_db()
        assert second.answer_text == "Yes"
        assert (second.task_session_id, second.session_id, second.run_id, second.tool_use_id, second.generation) == (
            tasks[1].session_id,
            "session-1",
            "run-1",
            "tool-1",
            1,
        )
        assert all(task.child_tasks.filter(execution_reason__contains="Yes").exists() for task in tasks)

    def test_a_marker_only_ticket_subject_folds_across_producers(self) -> None:
        ticket = Ticket.objects.create()
        card = replace(owner_card(), about=_ABOUT)
        first, second = [
            DeferredQuestion.record(
                "Which columns should the export include?", dedupe_marker=f"planning:{ticket.pk}:{topic}", card=card
            )
            for topic in ("reports", "exports")
        ]

        assert drain_pending_questions([first, second]).folded == 1
        assert list(DeferredQuestion.owner_pending()) == [first]

    def test_expiry_allows_a_fresh_question_under_a_folded_marker(self) -> None:
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket)
        card = replace(owner_card(), about=_ABOUT)
        words = "Which columns should the export include?"
        first, second = [
            DeferredQuestion.record(words, card=card, dedupe_marker=marker, task_session=session)
            for marker in ("first", "second")
        ]
        assert drain_pending_questions([first, second]).folded == 1
        first.mark_stale("No answer arrived", resolver_id="age_backstop")

        again = DeferredQuestion.record(words, card=card, dedupe_marker=second.dedupe_marker, task_session=session)

        assert again.pk != second.pk
        assert again.is_pending

    def test_a_folded_waiter_retries_a_refused_resume(self) -> None:
        ticket = planned_ticket(short_description="Set the export format")
        session = Session.objects.create(ticket=ticket)
        task = Task.objects.create(ticket=ticket, session=session, phase="coding")
        card = replace(owner_card(), about=_ABOUT)
        words = "Should we include the export date?"
        keeper = DeferredQuestion.record(words, card=card, dedupe_marker="keeper", task_session=session)
        alias = DeferredQuestion.record(
            words, card=card, dedupe_marker="waiter", parked_task=task, task_session=session
        )
        assert drain_pending_questions([keeper, alias]).folded == 1
        assert keeper.apply_answer("Yes", resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        with patch("teatree.core.models.task_handoff.schedule_resume", side_effect=TaskMintRefusedError("wait")):
            drain_pending_questions()
        alias.refresh_from_db()
        assert alias.answered_at is None
        assert not task.child_tasks.exists()

        drain_pending_questions()
        alias.refresh_from_db()
        assert alias.answer_text == "Yes"
        assert task.child_tasks.filter(execution_reason__contains="Yes").exists()

    def test_live_post_review_closes_on_its_structured_merge_request(self) -> None:
        PullRequest.objects.create(
            ticket=Ticket.objects.create(overlay=CORE_OVERLAY_NAME, short_description="Improve the export dialog"),
            url=_URL,
            iid="42",
            repo="example/project",
        )
        review = f"{_URL}/reviews/7"
        card = ask_owner_to_approve_post(_URL, review_url=review)
        assert card is not None
        assert card.evidence["subject"] == review
        with patch("teatree.backends.loader.pr_open_state", return_value=PrOpenState.CLOSED) as read:
            assert drain_pending_questions([card]).drained == 1
        read.assert_called_once_with(_URL)

    def test_a_failed_basis_read_leaves_that_card_pending_and_sweeps_the_next(self) -> None:
        card = owner_card(AdminDecision.ARCHITECTURE)
        basis = DeferredQuestion.record("Use the new dependency?", card=card, composed=True)
        assert basis.apply_answer("Yes.", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        unreadable = DeferredQuestion.record("Use the new export?", card=card, composed=True)
        following = DeferredQuestion.record(basis.question, card=card, composed=True)
        lookup = question_coordinator.matching_owner_basis

        def find_basis(row: DeferredQuestion) -> DeferredQuestion | None:
            if row.pk == unreadable.pk:
                raise DatabaseError
            return lookup(row)

        with (
            patch.object(question_coordinator, "matching_owner_basis", side_effect=find_basis),
            patch("teatree.loop.question_drain.matching_owner_basis", side_effect=find_basis, create=True),
        ):
            assert drain_pending_questions([unreadable, following]).reused == 1
        unreadable.refresh_from_db()
        following.refresh_from_db()
        assert unreadable.is_pending
        assert following.answer_text == "Yes."

    def test_ticket_question_waits_after_its_only_change_closed(self) -> None:
        ticket = Ticket.objects.create(state=Ticket.State.CODED)
        session = Session.objects.create(ticket=ticket)
        pr = PullRequest.objects.create(ticket=ticket, url=_URL, iid="42", repo="example/project")
        first = DeferredQuestion.record("Which format should the export use?", task_session=session, card=owner_card())
        pr.mark_closed()
        pr.save()
        second = DeferredQuestion.record("Should the export include dates?", task_session=session, card=owner_card())

        assert second.is_pending
        assert drain_pending_questions().drained == 0
        assert {row.pk for row in live_owner_questions()} == {first.pk, second.pk}

    def test_a_ticket_halt_card_with_only_its_marker_linking_the_ticket_stays_open(self) -> None:
        ticket = Ticket.objects.create(state=Ticket.State.CODED)
        PullRequest.objects.create(
            ticket=ticket, url=_URL, iid="42", repo="example/project", state=PullRequest.State.CLOSED
        )
        card = DeferredQuestion.record(
            "Should I resume the export work?",
            dedupe_marker=asks.ask_marker(ticket, asks.AskKind.HALT, 1),
            card=replace(owner_card(), about=_ABOUT),
        )
        assert card.is_pending, card.dismissed_reason
        with patch("teatree.backends.loader.pr_open_state", return_value=PrOpenState.CLOSED):
            drain_pending_questions([card])
        card.refresh_from_db()
        assert card.is_pending, card.dismissed_reason

    def test_link_only_cards_follow_the_forge_without_a_local_pull_request(self) -> None:
        for index, state in enumerate(PrOpenState):
            with self.subTest(state=state):
                card = DeferredQuestion.record(
                    "Should I publish these changes?",
                    dedupe_marker=f"review:{index}",
                    card=replace(owner_card(), about=replace(_ABOUT, url=f"{_URL}{index}")),
                )
                with patch("teatree.backends.loader.pr_open_state", return_value=state):
                    drain_pending_questions([card])
                card.refresh_from_db()
                assert card.is_pending == (state in {PrOpenState.OPEN, PrOpenState.UNKNOWN})

    def test_one_decision_keeps_one_card_and_reports_only_new_folds(self) -> None:
        card = replace(owner_card(), about=_ABOUT)
        rows = [
            DeferredQuestion.objects.create(
                question=words, evidence=card.to_evidence(), options_json=card.options_json()
            )
            for words in ("Publish the changes?", "Publish the changes?", "Delete the draft?")
        ]
        with patch("teatree.backends.loader.pr_open_state", return_value=PrOpenState.OPEN):
            report = drain_pending_questions(reversed(rows))
            assert list(DeferredQuestion.pending()) == [rows[0], rows[2]]
            assert "Folded 1" in str(report)
            assert "Folded 0" in str(drain_pending_questions())

    def test_a_matching_number_on_another_forge_cannot_settle_the_link(self) -> None:
        url = _URL.replace("github.com", "elsewhere.example")
        card = DeferredQuestion.record(
            "Publish this change?", card=replace(owner_card(), about=replace(_ABOUT, url=url))
        )
        with patch("teatree.backends.loader.pr_open_state", return_value=PrOpenState.CLOSED) as read:
            drain_pending_questions([card])
        card.refresh_from_db()
        assert card.is_pending
        read.assert_not_called()

    def test_sweep_applies_a_matching_recorded_owner_answer(self) -> None:
        question = "Should we adopt the new dependency?"
        card = owner_card(AdminDecision.ARCHITECTURE)
        basis = DeferredQuestion.record(question, card=card, composed=True)
        assert basis.apply_answer("Yes.", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        pending = DeferredQuestion.record(question, card=card, composed=True)

        report = drain_pending_questions()

        pending.refresh_from_db()
        assert pending.answer_text == "Yes."
        assert "Reused 1" in str(report)
        assert "Reused 0" in str(drain_pending_questions())
