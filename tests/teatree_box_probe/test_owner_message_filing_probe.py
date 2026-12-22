"""The post-deploy check `critical:owner-message-filing`: a worker filed the first admin message since the start."""

import datetime as dt
from io import StringIO

from django.core.management import call_command
from django.db.migrations.recorder import MigrationRecorder
from django.utils import timezone

from teatree.box_probe.box_probe_rows import State
from teatree.box_probe.critical_workflows import CHECK_PREFIX, critical_workflow_rows
from teatree.box_probe.owner_message_filing_probe import owner_message_filing_verdict
from teatree.core.models.approval_policy import OWNER_MESSAGE_FILING
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.ops.models.owner_ask_message import OwnerAskMessage
from teatree.owner_asks.dispatch import tick
from teatree.owner_asks.filing import FILING_STARTS_MIGRATION
from tests._owner_ask_kit import OwnerWithTheLoopOnTestCase, owner_dm, switch_loop

CHECK = f"{CHECK_PREFIX}owner-message-filing"


def _message(ts: str) -> OwnerAskMessage:
    owner_dm(ts, text="please look at the release notes")
    return OwnerAskMessage.objects.get(durable_key__endswith=ts)


def _filed_by_its_worker(ts: str) -> OwnerAskMessage:
    message = _message(ts)
    assert message.pk in tick(timezone.now()).filing
    message.mark_not_an_ask("a greeting")
    return message


class TestTheFilingCheckIsADeployCheck(OwnerWithTheLoopOnTestCase):
    def test_the_box_probe_and_init_read_it_by_name(self) -> None:
        assert CHECK in {row.check for row in critical_workflow_rows()}

    def test_with_no_message_since_the_start_it_waits_for_the_first_one(self) -> None:
        state, detail = owner_message_filing_verdict()

        assert state is State.WARN
        assert "the first one proves it" in detail


class TestTheFirstMessageSinceTheStartDecidesIt(OwnerWithTheLoopOnTestCase):
    def test_filed_by_its_worker_it_is_ok(self) -> None:
        message = _filed_by_its_worker("1795700009.000100")

        state, detail = owner_message_filing_verdict()

        assert state is State.OK
        assert f"message {message.pk}" in detail

    def test_unfiled_within_the_stall_window_it_waits(self) -> None:
        _message("1795700009.000200")

        assert owner_message_filing_verdict()[0] is State.WARN

    def test_unfiled_past_the_stall_window_it_is_red(self) -> None:
        message = _message("1795700009.000300")

        state, detail = owner_message_filing_verdict(now=timezone.now() + dt.timedelta(hours=2))

        assert state is State.RED
        assert f"message {message.pk}" in detail

    def test_a_message_from_before_the_start_is_not_the_proof(self) -> None:
        backlog = _message("1795700009.000400")
        MigrationRecorder.Migration.objects.filter(app="ops", name=FILING_STARTS_MIGRATION).update(
            applied=timezone.now()
        )
        OwnerAskMessage.objects.filter(pk=backlog.pk).update(captured_at=timezone.now() - dt.timedelta(minutes=1))
        fresh = _filed_by_its_worker("1795700009.000410")

        state, detail = owner_message_filing_verdict(now=timezone.now() + dt.timedelta(hours=2))

        assert state is State.OK
        assert f"message {fresh.pk}" in detail

    def test_a_card_answer_no_worker_filed_is_not_the_proof(self) -> None:
        card = DeferredQuestion.objects.create(question="Narrow the patch?", slack_ts="1795700009.000001")
        answered = card.apply_answer("yes", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        assert answered is not None
        _message("1795700009.000450").mark_card_answer(answered)

        state, detail = owner_message_filing_verdict()

        assert state is State.WARN
        assert "the first one proves it" in detail

    def test_a_message_disposed_by_hand_with_no_worker_is_not_the_proof(self) -> None:
        _message("1795700009.000460").mark_not_an_ask("a greeting")

        assert owner_message_filing_verdict()[0] is State.WARN


class TestAFilerThatCannotStartIsRed(OwnerWithTheLoopOnTestCase):
    def test_the_owner_ask_loop_switched_off_is_red_though_the_message_is_filed(self) -> None:
        switch_loop(on=False)
        _filed_by_its_worker("1795700009.000500")

        state, detail = owner_message_filing_verdict()

        assert state is State.RED
        assert "owner_asks_loop_enabled is false" in detail

    def test_filing_set_to_ask_on_the_dial(self) -> None:
        _message("1795700009.000600")
        call_command("approval_dial", "set", OWNER_MESSAGE_FILING, "ask", stdout=StringIO())

        state, detail = owner_message_filing_verdict()

        assert state is State.RED
        assert "approval dial" in detail

    def test_the_start_migration_missing(self) -> None:
        MigrationRecorder.Migration.objects.filter(app="ops", name=FILING_STARTS_MIGRATION).delete()

        state, detail = owner_message_filing_verdict()

        assert state is State.RED
        assert FILING_STARTS_MIGRATION in detail
