"""Every owner message gets one disposition: a card answer is bound, any other message gets one worker to file it."""

import datetime as dt
import json
from collections.abc import Iterator
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db.migrations.recorder import MigrationRecorder
from django.db.models import QuerySet
from django.utils import timezone

from teatree.agent_sandbox.grants import GrantScope
from teatree.agent_sandbox.t3_routes import Via, classify
from teatree.agents.dispatch_refusal import pre_harness_refusal
from teatree.core.factory.task_retirement import retire_if_irrelevant
from teatree.core.mcp_registration import COLLEAGUE_ARG
from teatree.core.modelkit.phase_tools import tools_for_phase
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import ConfigSetting, Task, Ticket
from teatree.core.models.approval_dial import DIAL_CONFIG_KEY
from teatree.core.models.approval_policy import OWNER_MESSAGE_FILING
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.pending_chat_injection import DmContext, PendingChatInjection
from teatree.core.models.plan_decision import has_plan_decision
from teatree.core.models.ticket_dm_thread import TicketDmPost, TicketDmThread
from teatree.core.models.ticket_start_record import refuse_unapproved_start
from teatree.mcp.run_scope import ticket_references
from teatree.ops.models import Operator
from teatree.ops.models.operator import OperatorRole
from teatree.ops.models.owner_ask_dispatch import OwnerAskDispatch
from teatree.ops.models.owner_ask_message import Disposition, OwnerAskMessage
from teatree.ops.models.owner_ask_vocabulary import AskSource
from teatree.owner_asks.dispatch import tick
from teatree.owner_asks.filing import FILING_STARTS_MIGRATION, filing_started_at, start_filers
from teatree.owner_asks.owner_ask_pointer import ASKS_COMMAND, FILING_ROW_KIND, fingerprint_of
from teatree.owner_asks.owner_ask_settings import LOOP_ENABLED, TICK_CAP
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.env import RUN_TASK_ENV
from teatree.utils.url_slug import SYNTHETIC_LOOP_UMBRELLA_URL
from tests._agent_sandbox_bridge_kit import Bridge, running_bridge
from tests._owner_ask_kit import (
    OWNER_SLACK_ID,
    OwnerWithTheLoopOnTestCase,
    asks,
    filed_ask,
    owner_dm,
    raised_obligation,
    status_json,
)

TYPED = "write every review summary in the author voice and never paste what the requester typed in chat"
CARD_THREAD = "1795700000.000100"


def _filing_call(target: object) -> tuple[str, ...]:
    return (*ASKS_COMMAND.split(), "file", str(target), "--not-an-ask", "a greeting")


def _owner_reply(ts: str, *, text: str = "yes, narrow it", thread_ts: str = "") -> OwnerAskMessage:
    row = PendingChatInjection.record(
        channel="D0OWNER",
        slack_ts=ts,
        text=text,
        overlay=FACTORY_OVERLAY,
        context=DmContext(user_id=OWNER_SLACK_ID, thread_ts=thread_ts),
    )
    assert row is not None
    return OwnerAskMessage.objects.get(pending_chat_injection=row)


def _reply_in_card_thread(ts: str, text: str = "yes, narrow it") -> OwnerAskMessage:
    return _owner_reply(ts, text=text, thread_ts=CARD_THREAD)


def _loop_took_it_as_an_answer(message: OwnerAskMessage) -> None:
    injection = message.pending_chat_injection
    assert injection is not None
    assert injection.mark_loop_replied(PendingChatInjection.AnswerKind.QUESTION_REPLY)


def _answer_card_with(reply: OwnerAskMessage) -> DeferredQuestion:
    question = DeferredQuestion.objects.create(
        question="Narrow the patch?", slack_ts=CARD_THREAD, slack_channel="D0OWNER"
    )
    _loop_took_it_as_an_answer(reply)
    answered = question.apply_answer("yes", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
    assert answered is not None
    return answered


def _posted_card(posted_ts: str) -> DeferredQuestion:
    return DeferredQuestion.objects.create(question="Narrow the patch?", slack_ts=posted_ts, slack_channel="D0OWNER")


def _answered_by_the_loop(card: DeferredQuestion, reply: OwnerAskMessage) -> DeferredQuestion:
    _loop_took_it_as_an_answer(reply)
    answered = card.apply_answer("yes", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
    assert answered is not None
    return answered


def _message(ts: str) -> OwnerAskMessage:
    owner_dm(ts, text=TYPED)
    return OwnerAskMessage.objects.get(durable_key__endswith=ts)


class TestAMessageThatAnsweredACardIsBoundToIt(OwnerWithTheLoopOnTestCase):
    def test_the_tick_files_it_as_that_cards_answer_and_starts_no_worker_for_it(self) -> None:
        answer = _reply_in_card_thread("1795700001.000200")
        card = _answer_card_with(answer)

        report = tick(timezone.now())

        answer.refresh_from_db()
        assert report.bound == [answer.pk]
        assert (answer.disposition, answer.deferred_question_id) == (Disposition.CARD_ANSWER, card.pk)
        assert not Task.objects.exists()

    def test_an_answer_captured_before_the_filer_started_is_bound_to_its_card_and_gets_no_filer(self) -> None:
        started = filing_started_at()
        assert started is not None
        answer = _reply_in_card_thread("1795700001.000200")
        card = _answer_card_with(answer)
        OwnerAskMessage.objects.filter(pk=answer.pk).update(captured_at=started - dt.timedelta(days=1))

        report = tick(timezone.now())

        answer.refresh_from_db()
        assert (report.bound, report.filing) == ([answer.pk], [])
        assert (answer.disposition, answer.deferred_question_id) == (Disposition.CARD_ANSWER, card.pk)
        assert not Task.objects.exists()

    def test_a_request_written_in_the_thread_after_the_card_was_answered_is_filed_by_a_worker(self) -> None:
        answer = _reply_in_card_thread("1795700001.000200")
        _answer_card_with(answer)
        later = _reply_in_card_thread("1795700009.000900", text=TYPED)

        report = tick(timezone.now())

        later.refresh_from_db()
        assert (report.bound, report.filing) == ([answer.pk], [later.pk])
        assert later.disposition == Disposition.UNFILED

    def test_a_message_the_loop_never_took_for_the_answer_is_not_bound_when_the_card_closes_by_a_tap(self) -> None:
        aside = _reply_in_card_thread("1795700001.000200", text=TYPED)
        question = DeferredQuestion.objects.create(
            question="Narrow the patch?", slack_ts=CARD_THREAD, slack_channel="D0OWNER"
        )
        assert question.apply_answer("yes", resolved_via=DeferredQuestion.ResolvedVia.SLACK) is not None

        report = tick(timezone.now())

        aside.refresh_from_db()
        assert (report.bound, report.filing) == ([], [aside.pk])

    def test_a_reply_taken_for_an_answer_after_the_card_was_already_answered_is_not_that_cards_answer(self) -> None:
        card = DeferredQuestion.objects.create(
            question="Narrow the patch?", slack_ts=CARD_THREAD, slack_channel="D0OWNER"
        )
        assert card.apply_answer("yes", resolved_via=DeferredQuestion.ResolvedVia.SLACK) is not None
        late = _reply_in_card_thread("1795700009.000900", text=TYPED)
        _loop_took_it_as_an_answer(late)

        report = tick(timezone.now())

        late.refresh_from_db()
        assert (report.bound, late.disposition) == ([], Disposition.UNFILED)

    def test_a_reply_in_the_thread_of_a_card_nobody_answered_is_not_bound(self) -> None:
        DeferredQuestion.objects.create(question="Narrow the patch?", slack_ts=CARD_THREAD, slack_channel="D0OWNER")
        reply = _reply_in_card_thread("1795700001.000200")
        _loop_took_it_as_an_answer(reply)

        report = tick(timezone.now())

        reply.refresh_from_db()
        assert (report.bound, reply.disposition) == ([], Disposition.UNFILED)


class TestAReplyTheLoopAppliedIsBoundToItsCardWhicheverKeyFoundTheCard(OwnerWithTheLoopOnTestCase):
    def _assert_bound_to(self, reply: OwnerAskMessage, card: DeferredQuestion) -> None:
        report = tick(timezone.now())

        reply.refresh_from_db()
        assert report.bound == [reply.pk]
        assert (reply.disposition, reply.deferred_question_id) == (Disposition.CARD_ANSWER, card.pk)
        assert not Task.objects.exists()

    def test_a_top_level_reply_answering_the_only_card_of_the_channel(self) -> None:
        card = _posted_card("1795700005.000100")
        reply = _owner_reply("1795700010.000100")

        self._assert_bound_to(reply, _answered_by_the_loop(card, reply))

    def test_a_reply_in_a_thread_whose_card_was_posted_under_the_thread_root(self) -> None:
        root = "1795700020.000100"
        card = _posted_card("1795700021.000100")
        reply = _owner_reply("1795700022.000100", thread_ts=root)

        self._assert_bound_to(reply, _answered_by_the_loop(card, reply))

    def test_a_reply_in_a_ticket_thread_answering_the_card_posted_on_it(self) -> None:
        root = "1795700030.000100"
        ticket = Ticket.objects.create(issue_url="https://example.invalid/host/-/issues/3", overlay=FACTORY_OVERLAY)
        thread = TicketDmThread.objects.create(ticket=ticket, channel="D0OWNER", root_ts=root)
        card = _posted_card("1795700031.000100")
        TicketDmPost.objects.create(
            thread=thread, generation=0, channel="D0OWNER", slack_ts=card.slack_ts, question=card
        )
        reply = _owner_reply("1795700032.000100", thread_ts=root)

        self._assert_bound_to(reply, _answered_by_the_loop(card, reply))

    def test_a_reply_that_names_its_card_by_number(self) -> None:
        card = _posted_card("1795700040.000100")
        _posted_card("1795700041.000100")
        reply = _owner_reply("1795700042.000100", text=f"#{card.pk} yes")

        self._assert_bound_to(reply, _answered_by_the_loop(card, reply))

    def test_a_reply_two_answered_cards_could_have_taken_is_left_to_a_filing_worker(self) -> None:
        first, second = _posted_card("1795700050.000100"), _posted_card("1795700051.000100")
        reply = _owner_reply("1795700052.000100")
        _answered_by_the_loop(first, reply)
        assert second.apply_answer("no", resolved_via=DeferredQuestion.ResolvedVia.SLACK) is not None

        report = tick(timezone.now())

        reply.refresh_from_db()
        assert (report.bound, report.filing, reply.disposition) == ([], [reply.pk], Disposition.UNFILED)


class TestAnyOtherUnfiledMessageGetsOneFilingWorker(OwnerWithTheLoopOnTestCase):
    def test_one_worker_is_started_per_message_and_a_second_tick_starts_none(self) -> None:
        message = _message("1795700002.000300")

        first, second = tick(timezone.now()), tick(timezone.now())

        [worker] = Task.objects.all()
        assert (first.filing, second.filing) == ([message.pk], [])
        assert worker.phase == "restating"

    def test_the_brief_points_at_the_source_and_the_filing_command_and_holds_none_of_his_words(self) -> None:
        message = _message("1795700002.000300")

        tick(timezone.now())

        brief = Task.objects.get().execution_reason
        assert message.source_ref in brief
        assert f"asks file {message.pk}" in brief
        assert "--not-an-ask" in brief
        assert TYPED not in brief

    def test_the_slot_serves_the_worker_the_command_its_brief_names(self) -> None:
        message = _message("1795700002.000300")

        tick(timezone.now())

        worker = Task.objects.get()
        route = classify(["teatree", "asks", "file", str(message.pk), "--not-an-ask", "a greeting"])
        assert f"asks file {message.pk}" in worker.execution_reason
        assert (route.via, route.phase) == (Via.BRIDGED, worker.phase)

    def test_a_worker_that_ended_without_filing_is_replaced_once_the_stall_window_has_passed(self) -> None:
        message = _message("1795700002.000300")
        tick(timezone.now())
        Task.objects.update(status=Task.Status.FAILED, created_at=timezone.now() - dt.timedelta(hours=2))

        report = tick(timezone.now())

        assert report.filing == [message.pk]
        assert Task.objects.count() == 2

    def test_a_message_captured_before_the_filer_started_gets_a_filer_told_to_investigate_it_and_ask_him(self) -> None:
        started = filing_started_at()
        assert started is not None
        captured = started - dt.timedelta(days=3)
        backlog = _message("1795700002.000350")
        OwnerAskMessage.objects.filter(pk=backlog.pk).update(captured_at=captured)
        fresh = _message("1795700002.000360")

        report = tick(timezone.now())

        briefs = {task.ticket.issue_url: task.execution_reason for task in Task.objects.select_related("ticket")}
        old_brief = briefs[f"{SYNTHETIC_LOOP_UMBRELLA_URL}#{FILING_ROW_KIND}={backlog.pk}"]
        new_brief = briefs[f"{SYNTHETIC_LOOP_UMBRELLA_URL}#{FILING_ROW_KIND}={fresh.pk}"]
        assert report.filing == [backlog.pk, fresh.pk]
        assert OwnerAskMessage.objects.get(pk=backlog.pk).disposition == Disposition.UNFILED
        assert f"{captured:%Y-%m-%d}" in old_brief
        assert "an ask or issue already covers it" in old_brief
        assert f'asks file {backlog.pk} --summary "<your own summary>"' in old_brief
        assert "the request is filed only on a yes" in old_brief
        assert "before messages were filed" not in new_brief

    def test_a_message_that_was_filed_gets_no_worker(self) -> None:
        message = _message("1795700002.000300")
        message.mark_not_an_ask("a greeting")

        assert tick(timezone.now()).filing == []

    def test_a_message_nobody_filed_stays_listed_as_unfiled(self) -> None:
        message = _message("1795700002.000300")
        tick(timezone.now())

        assert [row["id"] for row in status_json()["unfiled"]] == [message.pk]
        assert asks("status")[0] == 1


class TestEveryOwnerMessageIsTrackedUntilItHasADisposition(OwnerWithTheLoopOnTestCase):
    def test_each_message_he_sends_is_one_unfiled_row_the_status_lists(self) -> None:
        messages = [_message(f"1795700003.00010{n}") for n in range(3)]

        assert [row["id"] for row in status_json()["unfiled"]] == [message.pk for message in messages]
        assert asks("status")[0] == 1

    def test_until_the_owner_says_yes_no_filing_worker_starts_and_no_message_is_dropped(self) -> None:
        call_command("approval_dial", "set", OWNER_MESSAGE_FILING, "ask", stdout=StringIO())
        messages = [_message(f"1795700003.00020{n}") for n in range(3)]

        reports = [tick(timezone.now()) for _ in range(3)]

        assert [report.filing for report in reports] == [[], [], []]
        assert not Task.objects.exists()
        assert [row["id"] for row in status_json()["unfiled"]] == [message.pk for message in messages]
        assert set(OwnerAskMessage.objects.values_list("disposition", flat=True)) == {Disposition.UNFILED}

    def test_a_message_stays_listed_until_its_worker_files_it(self) -> None:
        message = _message("1795700003.000300")
        tick(timezone.now())
        Task.objects.update(status=Task.Status.FAILED)

        assert [row["id"] for row in status_json()["unfiled"]] == [message.pk]

        message.mark_not_an_ask("a greeting")

        assert status_json()["unfiled"] == []


class TestTheFilingDialAndStartTime(OwnerWithTheLoopOnTestCase):
    def test_a_missing_start_migration_stops_filers(self) -> None:
        MigrationRecorder.Migration.objects.filter(app="ops", name=FILING_STARTS_MIGRATION).delete()
        _message("1795700003.000490")

        assert tick(timezone.now()).filing == []
        assert not Task.objects.exists()

    def test_with_no_dial_value_stored_a_message_from_after_the_deploy_is_filed(self) -> None:
        ConfigSetting.objects.filter(key=DIAL_CONFIG_KEY).delete()
        fresh = _message("1795700003.000500")

        assert tick(timezone.now()).filing == [fresh.pk]

    def test_a_message_from_before_the_deploy_requires_confirmation(self) -> None:
        ConfigSetting.objects.filter(key=DIAL_CONFIG_KEY).delete()
        MigrationRecorder.Migration.objects.filter(app="ops", name=FILING_STARTS_MIGRATION).update(
            applied=timezone.now()
        )
        backlog = _message("1795700003.000505")
        OwnerAskMessage.objects.filter(pk=backlog.pk).update(captured_at=timezone.now() - dt.timedelta(minutes=1))

        assert tick(timezone.now()).filing == [backlog.pk]
        assert OwnerAskMessage.objects.get(pk=backlog.pk).disposition == Disposition.UNFILED
        assert "before messages were filed" in Task.objects.get().execution_reason

    def test_the_dial_pauses_filers_and_switching_back_on_makes_paused_messages_backlog(self) -> None:
        call_command("approval_dial", "set", OWNER_MESSAGE_FILING, "ask", stdout=StringIO())
        while_off = _message("1795700003.000510")

        assert tick(timezone.now()).filing == []
        assert not Task.objects.exists()

        call_command("approval_dial", "set", OWNER_MESSAGE_FILING, "auto", stdout=StringIO())
        OwnerAskMessage.objects.filter(pk=while_off.pk).update(captured_at=timezone.now() - dt.timedelta(minutes=1))
        fresh = _message("1795700003.000520")

        assert tick(timezone.now()).filing == [while_off.pk, fresh.pk]
        assert OwnerAskMessage.objects.get(pk=while_off.pk).disposition == Disposition.UNFILED
        brief = Task.objects.get(ticket__issue_url__endswith=f"#{FILING_ROW_KIND}={while_off.pk}").execution_reason
        assert "the request is filed only on a yes" in brief


class TestFilingWorkersShareTheTickCap(OwnerWithTheLoopOnTestCase):
    def test_cap_plus_two_unfiled_messages_start_cap_workers_and_the_next_tick_the_rest(self) -> None:
        ConfigSetting.objects.set_value("overlays", {FACTORY_OVERLAY: {LOOP_ENABLED: True, TICK_CAP: 3}})
        messages = [_message(f"1795700003.00{number}000") for number in range(5)]

        first, second = tick(timezone.now()), tick(timezone.now())

        assert (len(first.filing), len(second.filing)) == (3, 2)
        assert sorted([*first.filing, *second.filing]) == sorted(message.pk for message in messages)

    def test_the_open_asks_a_tick_starts_workers_for_use_up_the_cap_the_filers_share(self) -> None:
        ConfigSetting.objects.set_value("overlays", {FACTORY_OVERLAY: {LOOP_ENABLED: True, TICK_CAP: 3}})
        obligations = [raised_obligation(f"Look into {number}.", origin="duty") for number in range(2)]
        messages = [_message(f"1795700003.00{number}000") for number in range(3)]

        first, second = tick(timezone.now()), tick(timezone.now())

        assert (sorted(first.dispatched), len(first.filing)) == (sorted(ask.pk for ask in obligations), 1)
        assert (second.dispatched, len(second.filing)) == ([], 2)
        assert sorted([*first.filing, *second.filing]) == sorted(message.pk for message in messages)


class TestFilingRunsWhileTheAskLoopIsOff(OwnerWithTheLoopOnTestCase):
    def setUp(self) -> None:
        super().setUp()
        ConfigSetting.objects.set_value("overlays", {FACTORY_OVERLAY: {LOOP_ENABLED: False, TICK_CAP: 2}})

    def test_the_filers_alone_are_capped_and_no_ask_worker_starts(self) -> None:
        filed_ask()
        messages = [_message(f"1795700003.00{number}000") for number in range(3)]

        first, second = tick(timezone.now()), tick(timezone.now())

        assert (first.enabled, first.dispatched) == (False, [])
        assert (len(first.filing), len(second.filing)) == (2, 1)
        assert sorted([*first.filing, *second.filing]) == sorted(message.pk for message in messages)
        assert not OwnerAskDispatch.objects.exists()

    def test_the_asks_command_says_the_ask_workers_are_off_and_names_what_it_filed(self) -> None:
        message = _message("1795700003.000100")

        out = asks("tick")[1]

        assert "switched off" in out
        assert f"filing=[{message.pk}]" in out


class TestFilingWorkersAreNotEachOthersNewerSibling(OwnerWithTheLoopOnTestCase):
    def test_every_filer_a_tick_starts_stays_open_when_the_relevance_rule_reads_it(self) -> None:
        messages = [_message(f"1795700004.00{number}000") for number in range(3)]

        report = tick(timezone.now())
        workers = list(Task.objects.order_by("pk"))
        retired = [worker.pk for worker in workers if retire_if_irrelevant(worker, at="test")]

        assert (report.filing, retired) == ([message.pk for message in messages], [])
        assert {worker.status for worker in Task.objects.all()} <= set(Task.Status.active())


class TestFilingRetainsTheOriginalMessagesDispositionAndRecovery(OwnerWithTheLoopOnTestCase):
    def test_the_worker_the_producer_starts_can_reach_its_harness_without_a_fake_build_plan(self) -> None:
        message = _message("1795700002.000300")
        assert tick(timezone.now()).filing == [message.pk]
        worker = Task.objects.get()

        assert pre_harness_refusal(worker, phase=worker.phase) is None

    def test_a_deterministic_worker_halt_does_not_mint_another_identical_worker(self) -> None:
        message = _message("1795700002.000300")
        assert tick(timezone.now()).filing == [message.pk]
        Task.objects.update(
            status=Task.Status.FAILED,
            failure_kind=FailureKind.CLI_TOO_OLD_FOR_MODEL,
            created_at=timezone.now() - dt.timedelta(hours=2),
        )

        assert tick(timezone.now()).filing == []
        assert Task.objects.count() == 1

    def test_an_environmental_halt_can_be_retried_after_the_existing_stall_window(self) -> None:
        message = _message("1795700002.000300")
        assert tick(timezone.now()).filing == [message.pk]
        Task.objects.update(
            status=Task.Status.FAILED,
            failure_kind=FailureKind.CREDENTIAL_EXHAUSTED,
            created_at=timezone.now() - dt.timedelta(hours=2),
        )

        assert tick(timezone.now()).filing == [message.pk]
        assert Task.objects.count() == 2

    def test_a_message_filed_after_candidate_selection_gets_no_worker(self) -> None:
        message = _message("1795700002.000300")
        iterator = QuerySet.iterator

        def selected_before_another_writer_filed_it(
            candidates: QuerySet[OwnerAskMessage], chunk_size: int | None = None
        ) -> Iterator[OwnerAskMessage]:
            for candidate in iterator(candidates, chunk_size):
                if candidates.model is OwnerAskMessage and candidate.pk == message.pk:
                    message.mark_not_an_ask("a greeting")
                yield candidate

        with patch.object(QuerySet, "iterator", selected_before_another_writer_filed_it):
            started, errors = start_filers(1)

        assert (started, errors) == ([], [])
        assert not Task.objects.exists()
        message.refresh_from_db()
        assert message.disposition == Disposition.NOT_AN_ASK


@pytest.mark.real_start_gate
class TestTheFilerBridgeUsesItsOriginalMessageAndReadOnlyPhase(OwnerWithTheLoopOnTestCase):
    def _filer(self) -> tuple[OwnerAskMessage, Task]:
        message = _message("1795700002.000300")
        assert tick(timezone.now()).filing == [message.pk]
        return message, Task.objects.get()

    def _token(
        self, bridge: Bridge, worker: Task, *, flags: tuple[str, ...] = (), refs: tuple[str, ...] | None = None
    ) -> str:
        return bridge.grants.mint(
            task_id=worker.pk,
            mcp_flags=flags,
            lifetime_seconds=60,
            scope=GrantScope(ticket_references(worker.ticket) if refs is None else refs, worker.phase),
        )

    def test_the_original_producer_reaches_the_real_preflight_and_its_own_authenticated_bridge_route(self) -> None:
        message, worker = self._filer()
        assert worker.phase == "restating"
        assert not has_plan_decision(worker.ticket)
        refuse_unapproved_start(worker.ticket, phase=worker.phase)
        assert pre_harness_refusal(worker, phase=worker.phase) is None

        with running_bridge() as bridge:
            result = bridge.client(self._token(bridge, worker), *_filing_call(message.pk), env={RUN_TASK_ENV: "999999"})

        assert result.returncode == 0, result.stderr
        seen = json.loads(result.stdout)
        assert seen["argv"][:5] == ["teatree", "asks", "file", str(message.pk), "--not-an-ask"]
        assert seen["env"][RUN_TASK_ENV] == str(worker.pk)
        assert not has_plan_decision(worker.ticket)

    def test_the_same_phase_cannot_file_another_message_or_use_an_unknown_scope(self) -> None:
        message, worker = self._filer()
        foreign = _message("1795700002.000400")
        before = list(OwnerAskMessage.objects.order_by("pk").values())
        cases = [(str(foreign.pk), None), ("999999", None), (str(message.pk), (str(worker.ticket_id),))]
        with running_bridge() as bridge:
            for target, refs in cases:
                with self.subTest(target=target, refs=refs):
                    result = bridge.client(self._token(bridge, worker, refs=refs), *_filing_call(target))
                    assert result.returncode != 0
                    assert result.stdout == ""
        assert list(OwnerAskMessage.objects.order_by("pk").values()) == before

    def test_a_colleague_grant_cannot_use_even_the_filers_own_route(self) -> None:
        message, worker = self._filer()
        with running_bridge() as bridge:
            result = bridge.client(self._token(bridge, worker, flags=(COLLEAGUE_ARG,)), *_filing_call(message.pk))
        assert result.returncode != 0
        assert result.stdout == ""

    def test_the_filer_has_no_repository_write_edit_fanout_or_general_mcp_write_capability(self) -> None:
        _message_row, worker = self._filer()
        tools = tools_for_phase(worker.phase)
        assert "shell" in tools
        assert not tools & {"write_file", "edit_file", "dispatch_subtask", "mcp_write"}

    def test_a_non_admin_message_is_not_given_a_filer_or_an_implicit_start_grant(self) -> None:
        colleague = Operator.objects.create(
            gitlab_handle="colleague", slack_id="U0COLLEAGUE", role=OperatorRole.COLLABORATOR
        )
        message = OwnerAskMessage.objects.capture(
            fingerprint=fingerprint_of("please inspect the view"),
            source=AskSource.SLACK_DM,
            durable_key="slack:t3-teatree:foreign",
            asker=colleague,
        )
        before = OwnerAskMessage.objects.filter(pk=message.pk).values().get()

        assert start_filers(1) == ([], [])
        assert not Task.objects.exists()
        assert OwnerAskMessage.objects.filter(pk=message.pk).values().get() == before
