"""An admin's Slack message to the coordinator starts tickets through ``ticket_start``, and nothing else does."""

import dataclasses
import tempfile
import time
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.test import TransactionTestCase
from django.utils import timezone
from mcp.server.mcpserver.exceptions import ToolError

from teatree.agents.live_mailbox import LiveMailboxBroker, MailboxIdentity
from teatree.core.answering.admin_message_start import ROUTE, STARTS_PER_CALL, StartStatus
from teatree.core.factory.report import ReportKind, report
from teatree.core.intake.ticket_start_approval import sweep
from teatree.core.modelkit.phases import COORDINATING_PHASE
from teatree.core.models import DeferredQuestion, DmContext, PendingChatInjection, SessionCommand, Task, Ticket
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.known_issue import KnownIssue
from teatree.core.models.thread_binding import slack_command_id
from teatree.core.models.ticket_start_record import (
    StartSource,
    approve_start,
    never_start,
    refuse_start_forever,
    start_approval,
)
from teatree.loop.slack_answer.cycle import run_slack_answer_cycle
from teatree.mcp.access import LOCAL_COLLEAGUE, acting_as
from teatree.mcp.server import build_server
from teatree.types import RawAPIDict
from tests._escalation_peers import live_task_of
from tests._owner_channel import OWNER_SLACK_ID, FakeSlack, register_slack_person
from tests.factories import SessionFactory, TaskFactory
from tests.teatree_mcp._call_tool_result import payloads

pytestmark = pytest.mark.real_start_gate

SECOND_ADMIN = "U2ADMIN"
CHANNEL = "D1"
ISSUE = "https://gitlab.com/team/repo/-/issues/{}"
NO_MAILBOX = {"T3_AGENT_MAILBOX_SOCKET": "", "T3_AGENT_MAILBOX_TOKEN": ""}


def _open_reports() -> set[str]:
    rows = KnownIssue.objects.filter(kind=ReportKind.START_CARD_NOT_RAISED, resolved_at__isnull=True)
    return set(rows.values_list("fingerprint", flat=True))


def _ticket(number: int, **fields: object) -> Ticket:
    return Ticket.objects.create(
        issue_url=ISSUE.format(number), overlay="t3-teatree", short_description=f"Ticket {number}", **fields
    )


class _ChatCase(TransactionTestCase):
    """The real Slack cycle, a real mailbox broker and the real MCP server; only Slack's own client is a fake."""

    def setUp(self) -> None:
        register_slack_person(SECOND_ADMIN, superuser=True)
        runtime = self.enterContext(tempfile.TemporaryDirectory())
        self.broker = self.enterContext(LiveMailboxBroker(runtime_dir=Path(runtime)))
        self.slack = FakeSlack()
        self.enterContext(
            patch("teatree.core.answering.admin_message_start.messaging_from_overlay", return_value=self.slack)
        )

    def _message(self, *texts: str, user: str = OWNER_SLACK_ID) -> tuple[Task, str]:
        """Messages through the listener rows, the asker ranking and the dispatch; the run is then claimed.

        Several texts arrive as one coalesced batch; the first one's timestamp is returned.
        """
        stamps = [f"{time.time() + index / 1000:.6f}" for index in range(len(texts))]
        for ts, text in zip(stamps, texts, strict=True):
            row = PendingChatInjection.record(
                channel=CHANNEL, slack_ts=ts, text=text, overlay="", context=DmContext(user_id=user)
            )
            assert row is not None
        run_slack_answer_cycle(messaging_resolver=lambda _overlay: self.slack)
        task = Task.objects.filter(phase=COORDINATING_PHASE).order_by("-pk").get()
        Task.objects.filter(pk=task.pk).update(status=Task.Status.CLAIMED)
        task.refresh_from_db()
        return task, stamps[0]

    def _register(self, task: Task) -> MailboxIdentity:
        return self.broker.register(
            room=str(task.ticket_id), harness="claude_sdk", label=f"task {task.pk}", task=live_task_of(task)
        )

    @staticmethod
    def _call(identity: MailboxIdentity | None, tickets: list[str], *, reason: str = "") -> list[dict]:
        with patch("teatree.mcp.server.get_all_overlays", return_value={}):
            server = build_server()
        with patch.dict("os.environ", NO_MAILBOX if identity is None else identity.mcp_env()):
            return payloads(async_to_sync(server.call_tool)("ticket_start", {"tickets": tickets, "reason": reason}))


class TestTheAdminsMessageStartsTickets(_ChatCase):
    def _start(
        self, text: str, tickets: list[str], *, user: str = OWNER_SLACK_ID, reason: str = ""
    ) -> tuple[list[dict], str]:
        task, ts = self._message(text, user=user)
        return self._call(self._register(task), tickets, reason=reason), ts

    def test_a_message_starts_two_tickets_and_queues_their_planning(self) -> None:
        first, second = _ticket(1178), _ticket(1179)

        outcomes, ts = self._start("start 1178 and 1179", [str(first.pk), ISSUE.format(1179)], reason="start")

        assert [outcome["status"] for outcome in outcomes] == [StartStatus.STARTED, StartStatus.STARTED]
        for ticket in (first, second):
            ticket.refresh_from_db()
            assert start_approval(ticket)["by"] == f"admin-slack:{OWNER_SLACK_ID}:{CHANNEL}:{ts}"
            assert start_approval(ticket)["source"] == StartSource.ADMIN_MESSAGE
            assert ticket.state == Ticket.State.WORK_STARTED
            assert ticket.acting_admin == f"slack:{OWNER_SLACK_ID}"
            assert Task.objects.filter(ticket=ticket, phase="planning", status=Task.Status.PENDING).count() == 1

    def test_an_admin_other_than_the_first_starts_a_ticket_in_his_own_name(self) -> None:
        ticket = _ticket(1180)

        outcomes, ts = self._start("start 1180", ["1180"], user=SECOND_ADMIN)

        assert outcomes[0]["status"] == StartStatus.STARTED
        assert start_approval(Ticket.objects.get(pk=ticket.pk))["by"] == f"admin-slack:{SECOND_ADMIN}:{CHANNEL}:{ts}"

    def test_a_second_call_changes_nothing(self) -> None:
        ticket = _ticket(1181)
        task, _ts = self._message("start 1181")
        identity = self._register(task)
        self._call(identity, [str(ticket.pk)])
        approved = start_approval(Ticket.objects.get(pk=ticket.pk))

        again = self._call(identity, [str(ticket.pk), ISSUE.format(1181)])

        assert [outcome["status"] for outcome in again] == [StartStatus.ALREADY_STARTED, StartStatus.ALREADY_STARTED]
        assert start_approval(Ticket.objects.get(pk=ticket.pk)) == approved
        assert Task.objects.filter(ticket=ticket, phase="planning").count() == 1

    def test_a_ticket_answered_never_starts_only_when_the_message_gives_its_link(self) -> None:
        number_only, by_link, by_key = _ticket(1182), _ticket(1183), _ticket(1195)
        for ticket in (number_only, by_link, by_key):
            refuse_start_forever(ticket, by="slack:U0ADMIN")

        outcomes, _ts = self._start(
            f"start 1182, {ISSUE.format(1183)} and team/repo#1195",
            [str(number_only.pk), str(by_link.pk), str(by_key.pk)],
        )

        assert [outcome["status"] for outcome in outcomes] == [
            StartStatus.REFUSED,
            StartStatus.STARTED,
            StartStatus.STARTED,
        ]
        for ticket in (number_only, by_link, by_key):
            ticket.refresh_from_db()
        assert never_start(number_only) is not None
        assert start_approval(number_only) is None
        assert not Task.objects.filter(ticket=number_only).exists()
        for ticket in (by_link, by_key):
            assert never_start(ticket) is None
            assert ticket.state == Ticket.State.WORK_STARTED
            assert Task.objects.filter(ticket=ticket, phase="planning").count() == 1

    def test_a_ticket_the_message_does_not_name_is_refused(self) -> None:
        named, other = _ticket(1178), _ticket(1179)

        outcomes, _ts = self._start("start 1178", [str(named.pk), str(other.pk)])

        assert [outcome["status"] for outcome in outcomes] == [StartStatus.STARTED, StartStatus.REFUSED]
        assert "the message does not name this ticket" in outcomes[1]["detail"]
        assert start_approval(Ticket.objects.get(pk=other.pk)) is None
        assert not Task.objects.filter(ticket=other).exists()

    def test_the_same_stored_message_cannot_start_an_unnamed_ticket_on_a_second_call(self) -> None:
        named, other = _ticket(1178), _ticket(1179)
        task, _ts = self._message("start 1178")
        identity = self._register(task)
        self._call(identity, [str(named.pk)])

        again = self._call(identity, [str(named.pk), str(other.pk)])

        assert [outcome["status"] for outcome in again] == [StartStatus.ALREADY_STARTED, StartStatus.REFUSED]
        assert not Task.objects.filter(ticket=other).exists()

    def test_a_message_that_names_no_ticket_starts_nothing_and_says_what_to_name(self) -> None:
        first, second = _ticket(1193), _ticket(1194)

        outcomes, _ts = self._start("start the urgent ones", [str(first.pk), str(second.pk)])

        assert [outcome["status"] for outcome in outcomes] == [StartStatus.REFUSED, StartStatus.REFUSED]
        assert all("name it by its issue link, owner/repo#n or its number" in outcome["detail"] for outcome in outcomes)
        for ticket in (first, second):
            assert start_approval(Ticket.objects.get(pk=ticket.pk)) is None
            assert not Task.objects.filter(ticket=ticket).exists()

    def test_a_follow_up_row_of_the_same_batch_can_name_a_ticket(self) -> None:
        first, second = _ticket(1178), _ticket(1179)
        task, _ts = self._message("start 1178", "and 1179")

        outcomes = self._call(self._register(task), [str(first.pk), str(second.pk)])

        assert [outcome["status"] for outcome in outcomes] == [StartStatus.STARTED, StartStatus.STARTED]

    def test_a_number_that_reads_as_two_tickets_is_refused_until_the_message_gives_the_link(self) -> None:
        by_id = Ticket.objects.create(
            pk=777, issue_url=ISSUE.format(5), overlay="t3-teatree", short_description="Ticket 5"
        )
        by_number = _ticket(777)

        outcomes, _ts = self._start(f"start 777 and {ISSUE.format(777)}", ["777", ISSUE.format(777)])

        assert [outcome["status"] for outcome in outcomes] == [StartStatus.REFUSED, StartStatus.STARTED]
        assert "the number names more than one ticket, say the issue link" in outcomes[0]["detail"]
        assert not Task.objects.filter(ticket=by_id).exists()
        assert Task.objects.filter(ticket=by_number, phase="planning").count() == 1

    def test_an_issue_link_with_no_ticket_starts_nothing_where_no_overlay_starts_one(self) -> None:
        url = ISSUE.format(1196)
        task, _ts = self._message(f"start {url}")
        identity = self._register(task)
        unreadable = {"side_effect": ImproperlyConfigured("no overlay")}
        for overlays in ({"return_value": {}}, unreadable):
            with (
                self.subTest(overlays=overlays),
                patch("teatree.core.answering.admin_message_start.get_all_overlays", **overlays),
            ):
                [outcome] = self._call(identity, [url])

                assert outcome["status"] == StartStatus.REFUSED
                assert "no overlay starts an issue by link" in outcome["detail"]
                assert not Ticket.objects.filter(issue_url=url).exists()

    def test_a_reviewer_ticket_has_nothing_to_start(self) -> None:
        ticket = _ticket(1184, role=Ticket.Role.REVIEWER)

        outcomes, _ts = self._start("start 1184", [str(ticket.pk), "999999"])

        assert [outcome["status"] for outcome in outcomes] == [StartStatus.REFUSED, StartStatus.REFUSED]
        assert start_approval(Ticket.objects.get(pk=ticket.pk)) is None
        assert not Task.objects.filter(ticket=ticket).exists()

    def test_a_ticket_approved_earlier_but_never_planned_gets_its_planning_now(self) -> None:
        ticket = _ticket(1196)
        approve_start(ticket, by="operator:an-admin", source=StartSource.TERMINAL)
        approved = start_approval(Ticket.objects.get(pk=ticket.pk))
        task, _ts = self._message("start 1196")
        identity = self._register(task)

        first = self._call(identity, [str(ticket.pk)])
        again = self._call(identity, [str(ticket.pk)])

        assert first[0]["status"] == StartStatus.STARTED
        assert "was approved earlier and its planning had not begun" in first[0]["detail"]
        assert again[0]["status"] == StartStatus.ALREADY_STARTED
        assert start_approval(Ticket.objects.get(pk=ticket.pk)) == approved
        assert Ticket.objects.get(pk=ticket.pk).acting_admin == f"slack:{OWNER_SLACK_ID}"
        assert Task.objects.filter(ticket=ticket, phase="planning").count() == 1

    def test_a_start_by_message_clears_the_report_of_a_card_that_could_not_be_raised(self) -> None:
        ticket = _ticket(1198)
        report(ReportKind.START_CARD_NOT_RAISED, subject=str(ticket.pk), summary="no card could be raised")
        assert _open_reports() == {f"{ReportKind.START_CARD_NOT_RAISED}:{ticket.pk}"}

        self._start("start 1198", [str(ticket.pk)])
        sweep()

        assert _open_reports() == set()

    def test_every_outcome_that_reached_the_run_authorizes(self) -> None:
        reached = sorted(SessionCommand.REACHED_THE_RUN)
        tickets = [_ticket(1300 + index) for index in range(len(reached))]
        task, _ts = self._message("start " + " ".join(str(1300 + index) for index in range(len(reached))))
        identity = self._register(task)
        for ticket, outcome in zip(tickets, reached, strict=True):
            with self.subTest(outcome=outcome):
                SessionCommand.objects.filter(task=task).update(outcome=outcome)

                assert self._call(identity, [str(ticket.pk)])[0]["status"] == StartStatus.STARTED

    def test_an_answer_to_a_parked_coordinator_in_another_channel_authorizes(self) -> None:
        ticket = _ticket(1197)
        task, _ts = self._message("something else")
        SessionCommand.objects.filter(task=task).delete()
        PendingChatInjection.objects.all().delete()
        ts = f"{time.time():.6f}"
        PendingChatInjection.record(
            channel="C0CARDS", slack_ts=ts, text="start 1197", overlay="", context=DmContext(user_id=OWNER_SLACK_ID)
        )
        SessionCommand.objects.create(
            command_id=slack_command_id("", "C0CARDS", ts),
            ticket=task.ticket,
            task=task,
            text="start 1197",
            outcome="answered_resume",
        )

        outcomes = self._call(self._register(task), [str(ticket.pk)])

        assert outcomes[0]["status"] == StartStatus.STARTED
        assert start_approval(Ticket.objects.get(pk=ticket.pk))["by"] == f"admin-slack:{OWNER_SLACK_ID}:C0CARDS:{ts}"

    def test_a_ticket_past_planning_is_left_alone(self) -> None:
        ticket = _ticket(1185, state=Ticket.State.MERGED)

        outcomes, _ts = self._start("start 1185", [str(ticket.pk)])

        assert [outcome["status"] for outcome in outcomes] == [StartStatus.ALREADY_STARTED]
        assert start_approval(Ticket.objects.get(pk=ticket.pk)) is None
        assert not Task.objects.filter(ticket=ticket).exists()

    def test_a_refusal_to_plan_is_reported_and_the_approval_stays(self) -> None:
        ticket = _ticket(1189)

        with patch.object(Ticket, "begin_planning", side_effect=InvalidTransitionError("no seat")):
            outcomes, _ts = self._start("start 1189", [str(ticket.pk)])

        assert outcomes[0]["status"] == StartStatus.REFUSED
        assert "planning was refused: no seat" in outcomes[0]["detail"]
        assert start_approval(Ticket.objects.get(pk=ticket.pk)) is not None

    def test_a_ticket_set_aside_after_planning_began_is_refused_and_nothing_is_written(self) -> None:
        ticket = _ticket(1190, state=Ticket.State.PLAN_RECORDED)
        refuse_start_forever(ticket, by="slack:U0ADMIN")

        outcomes, _ts = self._start(f"start {ISSUE.format(1190)}", [str(ticket.pk)])

        assert outcomes[0]["status"] == StartStatus.REFUSED
        assert "set aside from plan_recorded" in outcomes[0]["detail"]
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED
        assert never_start(ticket) is not None
        assert start_approval(ticket) is None
        assert not Task.objects.filter(ticket=ticket).exists()

    def test_a_held_ticket_the_message_names_is_released_and_its_planning_queued(self) -> None:
        ticket = _ticket(1192)
        ticket.put_on_hold(reason="waits for the customer", by=f"slack:{OWNER_SLACK_ID}")
        ticket.save()

        outcomes, _ts = self._start("start 1192", [str(ticket.pk)])

        assert outcomes[0]["status"] == StartStatus.STARTED
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED
        assert "hold" not in ticket.extra
        assert Task.objects.filter(ticket=ticket, phase="planning").count() == 1

    def test_a_held_ticket_an_admin_then_ignored_is_brought_back_and_its_planning_queued(self) -> None:
        ticket = _ticket(1194)
        ticket.put_on_hold(reason="waits for the customer", by=f"slack:{OWNER_SLACK_ID}")
        ticket.save()
        ticket.ignore()
        ticket.save()

        outcomes, _ts = self._start("start 1194", [str(ticket.pk)])

        assert outcomes[0]["status"] == StartStatus.STARTED
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED
        assert not {"hold", "held_from", "ignored_from"} & ticket.extra.keys()
        assert Task.objects.filter(ticket=ticket, phase="planning").count() == 1

    def test_a_ticket_held_after_planning_began_is_refused_and_stays_held(self) -> None:
        ticket = _ticket(1193, state=Ticket.State.CODED)
        ticket.put_on_hold()
        ticket.save()

        outcomes, _ts = self._start("start 1193", [str(ticket.pk)])

        assert outcomes[0]["status"] == StartStatus.REFUSED
        assert "set aside from coded" in outcomes[0]["detail"]
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.ON_HOLD
        assert not Task.objects.filter(ticket=ticket).exists()

    def test_a_ticket_that_moved_on_before_planning_is_reported_as_approved_and_not_plannable(self) -> None:
        ticket = _ticket(1191)

        with patch.object(Ticket, "begin_planning_if_early_author", return_value=None):
            outcomes, _ts = self._start("start 1191", [str(ticket.pk)])

        assert outcomes[0]["status"] == StartStatus.REFUSED
        assert "is approved, but it is" in outcomes[0]["detail"]
        assert start_approval(Ticket.objects.get(pk=ticket.pk)) is not None

    def test_an_empty_list_is_refused(self) -> None:
        task, _ts = self._message("start nothing")

        with pytest.raises(ToolError, match="name at least one ticket"):
            self._call(self._register(task), [" "])

    def test_more_than_the_cap_is_refused_whole(self) -> None:
        tickets = [_ticket(2000 + number) for number in range(STARTS_PER_CALL + 1)]
        task, _ts = self._message("start them all")

        with pytest.raises(ToolError, match=f"at most {STARTS_PER_CALL}"):
            self._call(self._register(task), [str(ticket.pk) for ticket in tickets])

        assert not any(start_approval(Ticket.objects.get(pk=ticket.pk)) for ticket in tickets)

    def test_the_cap_itself_is_served(self) -> None:
        task, _ts = self._message("start them all")

        outcomes = self._call(self._register(task), [str(900_000 + number) for number in range(STARTS_PER_CALL)])

        assert len(outcomes) == STARTS_PER_CALL


class TestNobodyElseStartsATicket(_ChatCase):
    def setUp(self) -> None:
        super().setUp()
        self.ticket = _ticket(1186)

    def _refused(self, identity: MailboxIdentity | None) -> None:
        with pytest.raises(ToolError, match=ROUTE):
            self._call(identity, [str(self.ticket.pk)])
        assert start_approval(Ticket.objects.get(pk=self.ticket.pk)) is None
        assert not Task.objects.filter(ticket=self.ticket).exists()

    def _coordinator_run(self) -> Task:
        task, _ts = self._message("start 1186")
        return task

    def test_a_coder_run_is_refused(self) -> None:
        own = _ticket(1187)
        coder = TaskFactory.create(
            ticket=own,
            session=SessionFactory.create(ticket=own, agent_id="coding"),
            phase="coding",
            status=Task.Status.CLAIMED,
        )

        self._refused(self._register(coder))

    def test_a_coder_run_that_inherited_the_admins_message_is_still_refused(self) -> None:
        coordinator = self._coordinator_run()
        own = _ticket(1188, extra={"slack_answer": coordinator.slack_origin})
        coder = TaskFactory.create(
            ticket=own,
            session=SessionFactory.create(ticket=own, agent_id="coding"),
            phase="coding",
            status=Task.Status.CLAIMED,
        )
        SessionCommand.objects.filter(task=coordinator).update(task=coder)
        assert coder.slack_answer_context()["asker_level"] == "admin"

        self._refused(self._register(coder))

    def test_a_session_with_no_mailbox_identity_is_refused(self) -> None:
        self._refused(None)

    def test_an_attended_session_that_belongs_to_no_task_is_refused(self) -> None:
        self._refused(self.broker.register(room="", harness="interactive", label="attended"))

    def test_a_coordinator_run_that_records_no_asker_is_refused(self) -> None:
        task = self._coordinator_run()
        origin = {key: value for key, value in task.slack_origin.items() if key != "asker_level"}
        Task.objects.filter(pk=task.pk).update(slack_origin=origin)

        self._refused(self._register(task))

    def test_a_coordinator_run_recorded_for_a_colleague_is_refused(self) -> None:
        task = self._coordinator_run()
        Task.objects.filter(pk=task.pk).update(slack_origin={**task.slack_origin, "asker_level": "colleague"})

        self._refused(self._register(task))

    def test_a_finished_coordinator_run_is_refused(self) -> None:
        task = self._coordinator_run()
        Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)

        self._refused(self._register(task))

    def test_a_command_the_run_never_took_authorizes_nothing(self) -> None:
        task = self._coordinator_run()
        identity = self._register(task)
        for outcome in ("rejected", ""):
            with self.subTest(outcome=outcome):
                SessionCommand.objects.filter(task=task).update(outcome=outcome)

                self._refused(identity)

    def test_a_missing_identity_check_is_a_plain_refusal(self) -> None:
        identity = self._register(self._coordinator_run())

        with (
            patch("teatree.core.answering.admin_message_start.get_resolver", side_effect=KeyError("asker_level")),
            pytest.raises(ToolError, match="the identity check is not available"),
        ):
            self._call(identity, [str(self.ticket.pk)])

        assert start_approval(Ticket.objects.get(pk=self.ticket.pk)) is None

    def test_a_run_cannot_use_a_message_that_reached_another_run(self) -> None:
        run_a = self._coordinator_run()
        runs_without_it = []
        for own_command in ("", "rejected"):
            run = TaskFactory.create(
                ticket=run_a.ticket,
                session=SessionFactory.create(ticket=run_a.ticket, agent_id="coordinating"),
                phase=COORDINATING_PHASE,
                status=Task.Status.CLAIMED,
                slack_origin=run_a.slack_origin,
            )
            if own_command:
                SessionCommand.objects.create(
                    command_id=f"slack:own-{own_command}",
                    ticket=run.ticket,
                    task=run,
                    text="start 1186",
                    outcome="rejected",
                )
            runs_without_it.append(run)
        assert SessionCommand.objects.get(task=run_a).outcome in SessionCommand.REACHED_THE_RUN

        for run in runs_without_it:
            with self.subTest(run=run.pk):
                self._refused(self._register(run))

        assert self._call(self._register(run_a), [str(self.ticket.pk)])[0]["status"] == StartStatus.STARTED

    def test_a_sender_who_is_no_longer_an_admin_authorizes_nothing(self) -> None:
        task, _ts = self._message("start 1186", user=SECOND_ADMIN)
        get_user_model().objects.filter(username=SECOND_ADMIN.lower()).update(is_superuser=False, is_staff=False)

        self._refused(self._register(task))

    def test_a_message_the_listener_never_stored_is_refused(self) -> None:
        task = self._coordinator_run()
        PendingChatInjection.objects.all().delete()

        self._refused(self._register(task))

    def test_a_message_stored_hours_after_it_was_sent_is_a_replay_and_is_refused(self) -> None:
        task = self._coordinator_run()
        PendingChatInjection.objects.update(received_at=timezone.now() + timedelta(hours=3))

        self._refused(self._register(task))

    def test_a_colleagues_mcp_session_is_refused_by_the_access_table(self) -> None:
        identity = self._register(self._coordinator_run())

        with acting_as(LOCAL_COLLEAGUE), pytest.raises(ToolError, match="only an admin may use it"):
            self._call(identity, [str(self.ticket.pk)])

        assert start_approval(Ticket.objects.get(pk=self.ticket.pk)) is None


@dataclasses.dataclass
class _SlackWithThread(FakeSlack):
    thread: list[RawAPIDict] = dataclasses.field(default_factory=list)
    unreadable: bool = False

    def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[RawAPIDict]:
        _ = (channel, thread_ts)
        if self.unreadable:
            msg = "channel_not_found"
            raise RuntimeError(msg)
        return self.thread

    @staticmethod
    def is_own_message(message: RawAPIDict) -> bool:
        return message.get("bot_id") == "B1"


class TestAReplyInAThreadNamesTheIssueTheThreadLinked(_ChatCase):
    ROOT = "1700000000.000001"

    def _reply_in_thread(self, text: str, thread: list[RawAPIDict], *, unreadable: bool = False) -> list[dict]:
        slack = _SlackWithThread(thread=thread, unreadable=unreadable)
        target = "teatree.core.answering.admin_message_start.messaging_from_overlay"
        self.enterContext(patch(target, return_value=slack))
        task, ts = self._message(text)
        PendingChatInjection.objects.filter(slack_ts=ts).update(thread_ts=self.ROOT)
        return self._call(self._register(task), [ISSUE.format(1196)])

    def test_fix_this_starts_the_issue_the_factorys_root_post_linked(self) -> None:
        ticket = _ticket(1196)
        linked = {"ts": self.ROOT, "bot_id": "B1", "text": f"I filed the cause: <{ISSUE.format(1196)}>"}

        outcomes = self._reply_in_thread("no, fix this instead please", [linked])

        assert outcomes[0]["status"] == StartStatus.STARTED
        assert Task.objects.filter(ticket=ticket, phase="planning").count() == 1

    def test_fix_this_starts_the_issue_the_threads_card_is_about(self) -> None:
        ticket = _ticket(1196)
        card = DeferredQuestion.objects.create(question="Start it?", slack_ts=self.ROOT, slack_channel=CHANNEL)
        DeferredQuestion.objects.filter(pk=card.pk).update(task_session=SessionFactory(ticket=ticket))

        outcomes = self._reply_in_thread("fix this", [{"ts": self.ROOT, "bot_id": "B1", "text": "Start it?"}])

        assert outcomes[0]["status"] == StartStatus.STARTED

    def test_a_link_in_a_later_factory_post_of_the_thread_names_nothing(self) -> None:
        ticket = _ticket(1196)
        later = {"ts": "1700000000.000002", "bot_id": "B1", "text": f"also <{ISSUE.format(1196)}>"}

        outcomes = self._reply_in_thread("fix this", [{"ts": self.ROOT, "bot_id": "B1", "text": "hello"}, later])

        assert outcomes[0]["status"] == StartStatus.REFUSED
        assert start_approval(Ticket.objects.get(pk=ticket.pk)) is None

    def test_a_link_quoted_inside_the_factorys_root_post_names_nothing(self) -> None:
        ticket = _ticket(1196)
        relayed = {"ts": self.ROOT, "bot_id": "B1", "text": f"You wrote:\n> see <{ISSUE.format(1196)}>"}

        outcomes = self._reply_in_thread("fix this", [relayed])

        assert outcomes[0]["status"] == StartStatus.REFUSED
        assert start_approval(Ticket.objects.get(pk=ticket.pk)) is None

    def test_a_thread_link_never_overrides_a_never_answer(self) -> None:
        ticket = _ticket(1196)
        refuse_start_forever(ticket, by="slack:U0ADMIN")
        linked = {"ts": self.ROOT, "bot_id": "B1", "text": f"I filed the cause: <{ISSUE.format(1196)}>"}

        outcomes = self._reply_in_thread("no, fix this instead please", [linked])

        assert outcomes[0]["status"] == StartStatus.REFUSED
        assert never_start(Ticket.objects.get(pk=ticket.pk)) is not None
        assert not Task.objects.filter(ticket=ticket, phase="planning").exists()

    def test_a_thread_link_to_an_issue_with_no_ticket_starts_nothing(self) -> None:
        starter = MagicMock(return_value="not reached")
        overlay = MagicMock(start_linked_issue=starter)
        self.enterContext(
            patch("teatree.core.answering.admin_message_start.get_all_overlays", return_value={"t3-teatree": overlay})
        )
        linked = {"ts": self.ROOT, "bot_id": "B1", "text": f"I filed the cause: <{ISSUE.format(1196)}>"}

        outcomes = self._reply_in_thread("fix this", [linked])

        assert outcomes[0]["status"] == StartStatus.REFUSED
        starter.assert_not_called()

    def test_a_link_a_colleague_posted_in_the_thread_names_nothing(self) -> None:
        ticket = _ticket(1196)
        theirs = {"ts": self.ROOT, "user": "U9COLLEAGUE", "text": f"see <{ISSUE.format(1196)}>"}

        outcomes = self._reply_in_thread("fix this", [theirs])

        assert outcomes[0]["status"] == StartStatus.REFUSED
        assert start_approval(Ticket.objects.get(pk=ticket.pk)) is None

    def test_a_link_another_bot_posted_in_the_thread_names_nothing(self) -> None:
        ticket = _ticket(1196)
        other_bot = {"ts": self.ROOT, "bot_id": "B2", "text": f"<{ISSUE.format(1196)}>"}

        outcomes = self._reply_in_thread("fix this", [other_bot])

        assert outcomes[0]["status"] == StartStatus.REFUSED
        assert start_approval(Ticket.objects.get(pk=ticket.pk)) is None

    def test_a_thread_that_cannot_be_read_refuses_the_call_and_starts_nothing(self) -> None:
        ticket = _ticket(1196)

        with pytest.raises(ToolError, match="could not be read"):
            self._reply_in_thread("fix this", [], unreadable=True)

        assert start_approval(Ticket.objects.get(pk=ticket.pk)) is None
