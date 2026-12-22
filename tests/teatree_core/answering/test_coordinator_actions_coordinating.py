"""What a coordinating task's actions do: an admin's run has the whole table, a colleague's one admin card."""

from unittest.mock import patch

from django.test import TestCase

from teatree.core.answering.coordinator_actions import PeerReceipt, run_coordinator_actions
from teatree.core.answering.escalation import record_request
from teatree.core.modelkit.coordinator_action import CoordinatorActionKind
from teatree.core.modelkit.dispatch_origin import stamp_dispatch_origin
from teatree.core.modelkit.escalation_kinds import INTERNAL_KIND
from teatree.core.models import DeferredQuestion, Session, Task, Ticket
from teatree.core.models.deferred_question import DeferredQuestionError
from teatree.types import AskerLevel
from teatree.utils.standing_conversation import standing_conversation_anchor
from tests.factories import SessionFactory, TaskFactory

_WORK_URL = "https://github.com/souliane/teatree/issues/4084"
_OTHER_URL = "https://github.com/souliane/teatree/issues/4085"
_REPLY = {"kind": "message_peer", "ticket": _WORK_URL, "text": "Run the backfill first."}


class _Messenger:
    def __init__(self) -> None:
        self.calls: list[tuple[int, str]] = []

    def __call__(self, ticket: Ticket, text: str, _key: str) -> PeerReceipt:
        self.calls.append((ticket.pk, text))
        return PeerReceipt(accepted=True, detail="")


def _running(url: str) -> Task:
    ticket = Ticket.objects.create(
        overlay="t3-teatree", issue_url=url, short_description="Fix rounding", state=Ticket.State.WORK_STARTED
    )
    session = SessionFactory.create(ticket=ticket, agent_id="planning")
    return TaskFactory.create(ticket=ticket, session=session, phase="planning", status=Task.Status.CLAIMED)


def _coordinating(level: str | None, *, phase: str = "coordinating", requester: str = "U-1") -> Task:
    origin = {"channel": "D-1", "slack_ts": "1.0", "question": "status?"}
    ticket = Ticket.objects.create(
        issue_url=standing_conversation_anchor(overlay="t3-teatree", phase="coordinating", requester=requester),
        overlay="t3-teatree",
        short_description="the conversation",
    )
    return Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket, overlay="t3-teatree", agent_id=phase),
        phase=phase,
        status=Task.Status.CLAIMED,
        slack_origin=origin if level is None else {**origin, "asker_level": level},
    )


class TestACoordinatingTasksProposedActions(TestCase):
    def setUp(self) -> None:
        self.asker = _running(_WORK_URL)
        self.request = record_request(self.asker, kind=INTERNAL_KIND, message="Which migration order?")
        self.messenger = _Messenger()

    def _run(self, level: str | None, *actions: dict[str, str], phase: str = "coordinating") -> list[str]:
        return run_coordinator_actions(_coordinating(level, phase=phase), list(actions), messenger=self.messenger)

    def _request_is_open(self) -> bool:
        return DeferredQuestion.objects.get(pk=self.request.pk).is_pending

    def test_an_admins_turn_answers_the_open_request(self) -> None:
        receipts = self._run(AskerLevel.ADMIN, _REPLY)

        assert receipts == [f"Answered the open request from the agent working on <{_WORK_URL}|#4084>."]
        assert self.messenger.calls == [(self.asker.ticket_id, "Run the backfill first.")]
        assert not self._request_is_open()

    def test_a_turn_that_is_not_an_admins_runs_nothing(self) -> None:
        for level in (AskerLevel.COLLEAGUE, AskerLevel.UNKNOWN, "", None, "ADMIN "):
            with self.subTest(level=level):
                assert self._run(level, _REPLY) == []
                assert self.messenger.calls == []
                assert self._request_is_open()
            Ticket.objects.filter(issue_url__contains="#slack=standing/").delete()

    def test_an_admins_turn_runs_the_whole_action_table(self) -> None:
        kinds = sorted(CoordinatorActionKind)

        receipts = self._run(AskerLevel.ADMIN, *({"kind": str(kind)} for kind in kinds))

        assert len(receipts) == len(kinds)
        assert not [receipt for receipt in receipts if "coordinating phase" in receipt]

    def test_an_admins_turn_does_not_message_a_ticket_with_no_open_request(self) -> None:
        other = _running(_OTHER_URL)

        receipts = self._run(AskerLevel.ADMIN, {**_REPLY, "ticket": _OTHER_URL})

        assert receipts == ["Could not run message_peer: the conversation does not identify that work ticket."]
        assert self.messenger.calls == []
        assert self._request_is_open()
        assert other.status == Task.Status.CLAIMED

    def test_the_answering_phase_keeps_its_whole_table_whoever_asked(self) -> None:
        receipts = self._run(None, _REPLY, phase="answering")

        assert receipts == [f"Answered the open request from the agent working on <{_WORK_URL}|#4084>."]


def _queued(reason: str) -> Task:
    number = Ticket.objects.count() + 5000
    ticket = Ticket.objects.create(
        overlay="t3-teatree", issue_url=f"{_OTHER_URL}{number}", state=Ticket.State.WORK_STARTED
    )
    session = SessionFactory.create(ticket=ticket, agent_id="planning")
    return TaskFactory.create(
        ticket=ticket, session=session, phase="planning", status=Task.Status.PENDING, execution_reason=reason
    )


class TestAnAdminsCoordinatingRunCancelsItsOwnQueuedTask(TestCase):
    def setUp(self) -> None:
        self.coordinator = _coordinating(AskerLevel.ADMIN)

    def _cancel(self, task: Task, *, by: Task | None = None) -> list[str]:
        return run_coordinator_actions(by or self.coordinator, [{"kind": "cancel_task", "task": str(task.pk)}])

    def test_a_task_its_run_queued_is_cancelled(self) -> None:
        queued = _queued(stamp_dispatch_origin("Plan it.", {"T3_DISPATCHED_BY_TASK": str(self.coordinator.pk)}))

        receipts = self._cancel(queued)

        queued.refresh_from_db()
        assert receipts == [f"Cancelled TODO-{queued.pk}."]
        assert queued.status == Task.Status.FAILED

    def test_a_task_an_earlier_turn_of_the_same_conversation_queued_is_its_own(self) -> None:
        earlier = Task.objects.create(
            ticket=self.coordinator.ticket,
            session=self.coordinator.session,
            phase="coordinating",
            status=Task.Status.COMPLETED,
        )
        queued = _queued(stamp_dispatch_origin("Plan it.", {"T3_DISPATCHED_BY_TASK": str(earlier.pk)}))

        assert self._cancel(queued) == [f"Cancelled TODO-{queued.pk}."]

    def test_a_task_anyone_else_queued_is_not_cancelled(self) -> None:
        foreign = _queued("Plan it.")
        other_conversation = _queued(stamp_dispatch_origin("Plan it.", {"T3_DISPATCHED_BY_TASK": "999999"}))

        for task in (foreign, other_conversation):
            with self.subTest(task=task.pk):
                assert self._cancel(task) == [
                    "Could not run cancel_task: that task was not queued by this coordinator."
                ]
                task.refresh_from_db()
                assert task.status == Task.Status.PENDING

    def test_a_colleagues_run_cancels_nothing(self) -> None:
        colleague = _coordinating(AskerLevel.COLLEAGUE, requester="U-2")
        queued = _queued(stamp_dispatch_origin("Plan it.", {"T3_DISPATCHED_BY_TASK": str(colleague.pk)}))

        assert self._cancel(queued, by=colleague) == []
        queued.refresh_from_db()
        assert queued.status == Task.Status.PENDING


_WORK_REQUEST = {"kind": "request_work", "text": "Please add an export of the priority board to a spreadsheet."}


class TestAColleaguesWorkRequestBecomesOneAdminCard(TestCase):
    def test_the_request_is_one_card_in_the_admin_channel_and_nothing_starts(self) -> None:
        colleague = _coordinating(AskerLevel.COLLEAGUE)
        tasks_before = Task.objects.count()

        receipts = run_coordinator_actions(colleague, [_WORK_REQUEST])

        card = DeferredQuestion.objects.get()
        assert card.audience == DeferredQuestion.Audience.ADMIN_QUESTION
        assert _WORK_REQUEST["text"] in card.question or _WORK_REQUEST["text"] in str(card.evidence)
        assert receipts == ["I passed your request to the admins; nothing starts until one of them says so."]
        assert Task.objects.count() == tasks_before

    def test_the_same_request_twice_is_still_one_card(self) -> None:
        colleague = _coordinating(AskerLevel.COLLEAGUE)

        run_coordinator_actions(colleague, [_WORK_REQUEST])
        run_coordinator_actions(colleague, [_WORK_REQUEST])

        assert DeferredQuestion.objects.count() == 1

    def test_an_admin_or_an_unrecorded_asker_raises_no_colleague_card(self) -> None:
        for level in (AskerLevel.ADMIN, None):
            with self.subTest(level=level):
                run_coordinator_actions(_coordinating(level), [_WORK_REQUEST])
                assert not DeferredQuestion.objects.exists()
            Ticket.objects.filter(issue_url__contains="#slack=standing/").delete()

    def test_an_empty_request_raises_no_card(self) -> None:
        receipts = run_coordinator_actions(_coordinating(AskerLevel.COLLEAGUE), [{"kind": "request_work", "text": " "}])

        assert receipts == ["Could not pass your request on: it says nothing to pass on."]
        assert not DeferredQuestion.objects.exists()


_LONG_REQUEST = (
    "Please add an export of the priority board to a spreadsheet, with one row per ticket, "
    "the admin who acted for it, and the date it merged, so the weekly meeting can read it."
)


class TestAColleaguesRequestReachesTheAdminsWhole(TestCase):
    def test_any_request_is_one_card_with_a_plain_title_and_the_whole_text(self) -> None:
        for text in (
            _LONG_REQUEST,
            "Please rename the priority_board column on the export.",
            "Make the export 3x faster.",
        ):
            with self.subTest(text=text):
                receipts = run_coordinator_actions(
                    _coordinating(AskerLevel.COLLEAGUE), [{"kind": "request_work", "text": text}]
                )

                card = DeferredQuestion.objects.get()
                assert receipts == ["I passed your request to the admins; nothing starts until one of them says so."]
                assert card.evidence["about"]["title"] == "A colleague's request in Slack"
                assert card.evidence["quoted"] == text
            DeferredQuestion.objects.all().delete()
            Ticket.objects.filter(issue_url__contains="#slack=standing/").delete()

    def test_a_refused_card_is_reported_to_the_colleague_and_not_claimed_as_passed_on(self) -> None:
        with patch(
            "teatree.core.answering.coordinator_actions.ask", side_effect=DeferredQuestionError("the card is refused")
        ):
            receipts = run_coordinator_actions(_coordinating(AskerLevel.COLLEAGUE), [_WORK_REQUEST])

        assert receipts == ["Could not pass your request on to the admins: the card is refused."]


class TestAnAdminsCoordinatingRunRetractsItsOwnReply(TestCase):
    def test_retract_reply_reaches_its_own_check_instead_of_the_phase_refusal(self) -> None:
        receipts = run_coordinator_actions(
            _coordinating(AskerLevel.ADMIN), [{"kind": "retract_reply", "reply": "1794996099.000100"}]
        )

        assert receipts == ["Could not run retract_reply: no reply of this coordinator has that timestamp here."]
