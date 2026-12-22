"""The chaser: one card per row that needs the owner, recorded as a question, and their answer applied to the row."""

import datetime as dt
import json
from io import StringIO
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import OperationalError
from django.utils import timezone

from teatree.agents import one_shot
from teatree.core.backend_protocols import MessagingReadRefusedError
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.loop.inbound_reading import InboundIntent
from teatree.loop.question_binding import resolve_answer
from teatree.ops.models.owner_ask import OwnerAsk
from teatree.ops.models.owner_ask_dispatch import OwnerAskDispatch
from teatree.ops.models.owner_ask_values import Evidence
from teatree.ops.models.owner_ask_vocabulary import Actor, AskState, EventKind, RefKind, VersionKind, VersionStatus
from teatree.ops.models.owner_proof import OwnerProof
from teatree.owner_asks import cards
from teatree.owner_asks.cards import MARKER_PREFIX, CardKind
from teatree.owner_asks.owner_ask_pointer import reply_note
from teatree.owner_asks.stall import Stall
from tests._card_options import check_offered_choices
from tests._owner_ask_kit import (
    OWNER_SLACK_ID,
    OwnerWithTheLoopOnTestCase,
    ask_in,
    core_agrees_on_the_owner,
    filed_ask,
    owner_proof,
    raised_obligation,
    tick,
)

NARROWER = "A changelog for the order pages only."


def cards_of(ask: OwnerAsk) -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=f"{MARKER_PREFIX}{ask.pk}:").order_by("pk"))


def owner_answers(card: DeferredQuestion, answer: str, *, via: str = DeferredQuestion.ResolvedVia.SLACK) -> None:
    assert card.apply_answer(answer, resolved_via=via) is not None


def owner_types(card: DeferredQuestion, reply: str, *, label: str) -> None:
    with patch.object(one_shot, "run_one_shot_strict", return_value='{"option": 1}'):
        stored = resolve_answer(reply, card, reader=lambda _text: SimpleNamespace(intent=InboundIntent.INSTRUCTION))
    assert stored == f"{label}\n{reply}"
    owner_answers(card, stored)


class TestOnlyARowThatNeedsTheOwnerGetsACard(OwnerWithTheLoopOnTestCase):
    def test_a_delivered_ask_gets_one_owner_card_naming_its_id_and_no_worker_however_often_the_loop_ticks(self) -> None:
        ask = ask_in(AskState.DELIVERED)

        tick()
        tick()

        (card,) = cards_of(ask)
        assert f"ask {ask.pk}" in card.question
        assert card.audience == DeferredQuestion.Audience.ADMIN_QUESTION
        assert [o["label"] for o in json.loads(card.options_json)] == ["acknowledged", "not yet"]
        assert ask.events.filter(kind=EventKind.CHASED).count() == 1
        assert not OwnerAskDispatch.objects.filter(ask=ask).exists()

    def test_a_proposed_version_gets_a_card_while_the_worker_keeps_going(self) -> None:
        ask = filed_ask()
        ask.propose_version(VersionKind.NARROW, NARROWER, author=Actor.AGENT)

        tick()

        (card,) = cards_of(ask)
        assert f"ask {ask.pk}" in card.question
        assert OwnerAskDispatch.objects.filter(ask=ask).count() == 1

    def test_a_proposal_card_quotes_only_the_headline_of_the_proposal_without_credentials(self) -> None:
        ask = filed_ask()
        proposal = "Narrow it to the Slack patches, using glpat-abc123\n" + "and defer the rest. " * 12
        ask.propose_version(VersionKind.NARROW, proposal, author=Actor.AGENT)

        tick()

        (card,) = cards_of(ask)
        assert card.evidence["quoted"] == "Narrow it to the Slack patches, using <redacted>"

    def test_rows_that_need_nothing_from_the_owner_get_no_card(self) -> None:
        for state in (AskState.ASKED, AskState.PLANNED, AskState.IN_FLIGHT):
            ask_in(state)

        tick()

        assert not DeferredQuestion.objects.filter(dedupe_marker__startswith=MARKER_PREFIX).exists()

    def test_a_delivered_proposed_or_stalled_obligation_the_owner_did_not_raise_gets_no_owner_card(self) -> None:
        delivered, proposed, stalled = raised_obligation(), raised_obligation(), raised_obligation()
        for step in (AskState.PLANNED, AskState.IN_FLIGHT, AskState.DELIVERED):
            delivered.advance(step, Evidence(RefKind.FILE, "/tmp/absent", "sha256:abc"), actor=Actor.AGENT)
        proposed.propose_version(VersionKind.NARROW, NARROWER, author=Actor.AGENT)
        owners = ask_in(AskState.DELIVERED)
        owners.propose_version(VersionKind.NARROW, NARROWER, author=Actor.AGENT)
        idle = Stall(stalled, timezone.now() - dt.timedelta(days=2), dt.timedelta(days=2), 0)
        owners_idle = Stall(owners, idle.last_activity_at, idle.idle, 0)

        for obligation in (delivered, proposed):
            assert cards.wanted(OwnerAsk.objects.get(pk=obligation.pk)) == []
        assert cards.wanted(stalled, idle) == []
        assert [chase.kind for chase in cards.wanted(OwnerAsk.objects.get(pk=owners.pk), owners_idle)] == [
            CardKind.DELIVERED,
            CardKind.VERSION,
            CardKind.STALLED,
        ]

    def test_an_obligation_worker_can_still_ask_the_owner_for_missing_input(self) -> None:
        obligation = raised_obligation()

        card = cards.ask_for_input(obligation, "Which of the two release branches is the supported one?")

        assert card.dedupe_marker.startswith(f"{MARKER_PREFIX}{obligation.pk}:{CardKind.INPUT}:")

    def test_a_worker_can_ask_the_owner_for_missing_input_once(self) -> None:
        ask = ask_in(AskState.IN_FLIGHT)

        call_command("asks", "need", str(ask.pk), "Which customer should the patch cover?", stdout=StringIO())
        (card,) = cards_of(ask)
        assert card.question == "Which customer should the patch cover?"
        with pytest.raises(CommandError, match="already waits"):
            call_command("asks", "need", str(ask.pk), "Which customer should the patch cover?", stdout=StringIO())

    def test_a_worker_question_is_scrubbed_before_it_is_stored_in_the_owner_card(self) -> None:
        ask = ask_in(AskState.IN_FLIGHT)

        call_command(
            "asks", "need", str(ask.pk), "Should I retry with glpat-abc123def456 for this customer?", stdout=StringIO()
        )

        (card,) = cards_of(ask)
        assert card.question == "Should I retry with <redacted> for this customer?"

    def test_a_second_question_waits_until_the_owner_answered_the_first(self) -> None:
        ask = ask_in(AskState.IN_FLIGHT)
        call_command("asks", "need", str(ask.pk), "Which customer should the patch cover?", stdout=StringIO())

        with pytest.raises(CommandError, match="already waits on a question"):
            call_command("asks", "need", str(ask.pk), "Which tenant is this patch for?", stdout=StringIO())

        assert len(cards_of(ask)) == 1

    def test_an_operational_problem_is_the_factorys_to_recover_and_never_a_card(self) -> None:
        ask = ask_in(AskState.IN_FLIGHT)

        with pytest.raises(CommandError, match="operational problem"):
            call_command("asks", "need", str(ask.pk), "The push failed, should I retry it?", stdout=StringIO())

        assert not cards_of(ask)

    def test_a_question_the_owner_card_rules_refuse_is_a_refusal_not_a_traceback(self) -> None:
        ask = ask_in(AskState.IN_FLIGHT)

        with pytest.raises(CommandError, match="card was refused"):
            call_command("asks", "need", str(ask.pk), "Tell me which customer", stdout=StringIO())

        assert not cards_of(ask)


class TestTheOwnersAnswerIsAppliedToItsRow(OwnerWithTheLoopOnTestCase):
    def test_each_emitted_delivery_choice_records_what_the_owner_decided(self) -> None:
        ask = ask_in(AskState.DELIVERED)
        tick()
        (card,) = cards_of(ask)

        def check(label: str) -> None:
            owner_answers(card, label)
            with core_agrees_on_the_owner():
                tick()
                tick()

            ask.refresh_from_db()
            card.refresh_from_db()
            assert card.applied_at is not None
            if label == "acknowledged":
                assert ask.state == AskState.ACKNOWLEDGED
                assert ask.events.filter(to_state=AskState.ACKNOWLEDGED).count() == 1
            elif label == "not yet":
                assert ask.state == AskState.DELIVERED
                assert ask.events.filter(actor=Actor.OWNER, observed=reply_note(label)).count() == 1
            else:
                pytest.fail(f"No delivery outcome for {label}")

        check_offered_choices(card, check)

    def test_each_emitted_proposal_choice_keeps_the_chosen_wording_in_force(self) -> None:
        ask = filed_ask()
        proposal = ask.propose_version(VersionKind.DEFER, NARROWER, author=Actor.AGENT)
        tick()
        (card,) = cards_of(ask)

        def check(label: str) -> None:
            owner_answers(card, label)
            with core_agrees_on_the_owner():
                tick()

            proposal.refresh_from_db()
            if label == "accept":
                assert ask.in_force_version().text == NARROWER
            elif label == "keep mine":
                assert ask.in_force_version().number == 1
                assert proposal.status == VersionStatus.SUPERSEDED
                assert ask.events.filter(kind=EventKind.VERSION_DECLINED).count() == 1
                assert "proposed" not in ask.next_step
            else:
                pytest.fail(f"No proposal outcome for {label}")

        check_offered_choices(card, check)

    def test_an_answer_that_did_not_come_from_an_owner_channel_closes_nothing(self) -> None:
        ask = ask_in(AskState.DELIVERED)
        tick()
        owner_answers(cards_of(ask)[0], "acknowledged", via=DeferredQuestion.ResolvedVia.AGENT)

        with core_agrees_on_the_owner():
            tick()

        ask.refresh_from_db()
        assert ask.state == AskState.DELIVERED
        assert ask.events.filter(observed__startswith="not applied").count() == 1


class TestALongerReplyIsReadByTheOptionItPicks(OwnerWithTheLoopOnTestCase):
    def test_a_longer_accept_puts_the_proposal_in_force(self) -> None:
        ask = filed_ask()
        ask.propose_version(VersionKind.DEFER, NARROWER, author=Actor.AGENT)
        tick()
        reply = "yes, take the narrower wording but leave the title alone"
        owner_types(cards_of(ask)[0], reply, label="accept")

        with core_agrees_on_the_owner():
            tick()

        assert ask.in_force_version().text == NARROWER
        assert not ask.events.filter(kind=EventKind.VERSION_DECLINED).exists()

    def test_a_longer_acknowledgement_closes_the_delivered_ask(self) -> None:
        ask = ask_in(AskState.DELIVERED)
        tick()
        owner_types(cards_of(ask)[0], "acknowledged, and thank you for the quick turnaround", label="acknowledged")

        with core_agrees_on_the_owner():
            tick()

        ask.refresh_from_db()
        assert ask.state == AskState.ACKNOWLEDGED


class TestTheChaserFollowsTheRow(OwnerWithTheLoopOnTestCase):
    def test_a_card_is_retired_when_its_ask_closes_another_way_and_a_proposal_when_it_is_decided(self) -> None:
        delivered, proposed = ask_in(AskState.DELIVERED), filed_ask()
        version = proposed.propose_version(VersionKind.DEFER, NARROWER, author=Actor.AGENT)
        tick()
        with core_agrees_on_the_owner():
            delivered.acknowledge(owner_proof())
            version.decline(owner_proof())

        tick()

        for ask in (delivered, proposed):
            (card,) = cards_of(ask)
            assert (card.dismissed_at is not None, card.answered_at) == (True, None)

    def test_an_answer_that_comes_after_its_ask_was_closed_is_kept_as_evidence_and_never_aborts_the_tick(self) -> None:
        ask = ask_in(AskState.DELIVERED)
        tick()
        (card,) = cards_of(ask)
        with core_agrees_on_the_owner():
            ask.acknowledge(owner_proof())
            owner_answers(card, "acknowledged")

            tick()

        card.refresh_from_db()
        assert card.applied_at is not None
        assert ask.events.filter(observed__startswith="not applied").count() == 1

    def test_a_card_core_drained_unanswered_is_asked_again_while_the_ask_still_needs_him(self) -> None:
        ask = ask_in(AskState.DELIVERED)
        tick()
        (first,) = cards_of(ask)
        first.mark_stale("drained after three escalations", resolver_id="question_drain")

        tick()
        tick()

        first_card, second_card = cards_of(ask)
        assert (first_card.dismissed_at is not None, second_card.dismissed_at, second_card.answered_at) == (
            True,
            None,
            None,
        )


class TestAnAnswerIsNeverLostToAFault(OwnerWithTheLoopOnTestCase):
    def test_an_answer_that_hit_a_database_error_is_applied_by_the_next_tick(self) -> None:
        ask = ask_in(AskState.DELIVERED)
        tick()
        owner_answers(cards_of(ask)[0], "acknowledged")
        real_acknowledge, calls = OwnerAsk.acknowledge, []

        def locked_once(row: OwnerAsk, proof: OwnerProof) -> object:
            calls.append(proof)
            if len(calls) == 1:
                msg = "canceling statement due to lock timeout"
                raise OperationalError(msg)
            return real_acknowledge(row, proof)

        with core_agrees_on_the_owner(), patch.object(OwnerAsk, "acknowledge", locked_once):
            tick()
            tick()

        ask.refresh_from_db()
        assert (ask.state, len(calls)) == (AskState.ACKNOWLEDGED, 2)


class TestAnAnswerThatCouldNotBeAppliedIsNoProgress(OwnerWithTheLoopOnTestCase):
    def test_the_stale_clock_keeps_running_past_a_card_answer_the_loop_could_not_apply(self) -> None:
        ask = ask_in(AskState.DELIVERED)
        tick()
        idle_since = timezone.now() - dt.timedelta(hours=5)
        OwnerAsk.objects.filter(pk=ask.pk).update(last_evidence_at=idle_since)
        owner_answers(cards_of(ask)[0], "acknowledged", via=DeferredQuestion.ResolvedVia.AGENT)

        with core_agrees_on_the_owner():
            tick()

        ask.refresh_from_db()
        assert ask.events.filter(observed__startswith="not applied").count() == 1
        assert ask.last_evidence_at == idle_since


class TestACardTheOwnerDismissedIsNotAskedAgainEveryTick(OwnerWithTheLoopOnTestCase):
    def test_a_dismissed_delivery_card_comes_back_only_once_the_ask_goes_stale_again(self) -> None:
        ask = ask_in(AskState.DELIVERED)
        tick()
        (card,) = cards_of(ask)
        assert DeferredQuestion.consume(card.pk, dismissed_reason="not now") is not None

        tick()
        tick()
        assert len(cards_of(ask)) == 1

        OwnerAsk.objects.filter(pk=ask.pk).update(last_evidence_at=timezone.now() - dt.timedelta(hours=30))
        tick()
        assert len(cards_of(ask)) == 2

    def test_a_dismissed_proposal_card_is_not_asked_again(self) -> None:
        ask = filed_ask()
        ask.propose_version(VersionKind.DEFER, NARROWER, author=Actor.AGENT)
        tick()
        (card,) = cards_of(ask)
        assert DeferredQuestion.consume(card.pk, dismissed_reason="not now") is not None

        tick()
        tick()

        assert len(cards_of(ask)) == 1


class TestADeliveredAskTheOwnerAnsweredNotYetIsChasedAgainOnceItGoesStale(OwnerWithTheLoopOnTestCase):
    def test_a_stale_flag_after_the_not_yet_brings_a_second_card_and_a_fresh_answer_is_applied(self) -> None:
        ask = ask_in(AskState.DELIVERED)
        tick()
        owner_answers(cards_of(ask)[0], "not yet")
        with core_agrees_on_the_owner():
            tick()
            tick()
        assert len(cards_of(ask)) == 1

        OwnerAsk.objects.filter(pk=ask.pk).update(last_evidence_at=timezone.now() - dt.timedelta(hours=30))
        with core_agrees_on_the_owner():
            tick()
            tick()

        again = cards_of(ask)
        assert len(again) == 2
        assert again[1].dedupe_marker != again[0].dedupe_marker
        owner_answers(again[1], "acknowledged")
        with core_agrees_on_the_owner():
            tick()
        ask.refresh_from_db()
        assert ask.state == AskState.ACKNOWLEDGED


class ThreadOf:
    def __init__(self, replies: list[dict[str, str]] | Exception) -> None:
        self.replies = replies

    def fetch_thread_replies(self, **_thread: str) -> list[dict[str, str]]:
        if isinstance(self.replies, Exception):
            raise self.replies
        return self.replies


def reply(user: str, text: str) -> dict[str, str]:
    return {"ts": f"{timezone.now().timestamp() + 5:.6f}", "user": user, "text": text}


class TestTheCardsThreadIsReadBeforeTheOwnerIsAskedAgain(OwnerWithTheLoopOnTestCase):
    def drained_delivery_card_in_a_thread(self) -> OwnerAsk:
        ask = ask_in(AskState.DELIVERED)
        tick()
        (card,) = cards_of(ask)
        assert card.mark_mirrored(channel="D0OWNER", slack_ts="1730000000.000100")
        card.mark_stale("drained after three escalations", resolver_id="question_drain")
        return ask

    def ticks_reading(self, thread: ThreadOf) -> None:
        with (
            patch("teatree.owner_asks.cards.messaging_from_overlay", return_value=thread),
            core_agrees_on_the_owner(),
        ):
            tick()
            tick()

    def test_a_typed_answer_already_in_the_cards_thread_is_applied_and_no_second_card_is_raised(self) -> None:
        ask = self.drained_delivery_card_in_a_thread()

        self.ticks_reading(ThreadOf([reply(OWNER_SLACK_ID, "acknowledged")]))

        ask.refresh_from_db()
        assert (ask.state, len(cards_of(ask))) == (AskState.ACKNOWLEDGED, 1)

    def test_a_reply_that_closes_the_ask_during_the_tick_leaves_no_card_for_its_proposal(self) -> None:
        ask = self.drained_delivery_card_in_a_thread()
        ask.propose_version(VersionKind.NARROW, NARROWER, author=Actor.AGENT)
        thread = ThreadOf([reply(OWNER_SLACK_ID, "acknowledged")])

        with (
            patch("teatree.owner_asks.cards.messaging_from_overlay", return_value=thread),
            core_agrees_on_the_owner(),
        ):
            tick()

        ask.refresh_from_db()
        assert ask.state == AskState.ACKNOWLEDGED
        assert not [card for card in cards_of(ask) if card.is_pending]

    def test_only_the_owners_reply_counts_and_one_that_is_not_a_yes_is_kept_once_without_a_second_card(self) -> None:
        ask = self.drained_delivery_card_in_a_thread()

        self.ticks_reading(ThreadOf([reply("U0STRANGER", "acknowledged"), reply(OWNER_SLACK_ID, "not yet")]))

        ask.refresh_from_db()
        assert (ask.state, len(cards_of(ask))) == (AskState.DELIVERED, 1)
        assert ask.events.filter(ref_kind="owner_message").count() == 1

    def test_a_reply_in_a_shared_thread_answers_the_later_card_waiting_there_not_this_ask(self) -> None:
        ask = self.drained_delivery_card_in_a_thread()
        (card,) = cards_of(ask)
        DeferredQuestion.objects.filter(pk=card.pk).update(topic_key="ticket:1", thread_ts=card.slack_ts)
        DeferredQuestion.objects.create(
            question="Which branch?",
            audience=DeferredQuestion.Audience.INTERNAL,
            slack_channel=card.slack_channel,
            slack_ts="1730000000.000200",
            thread_ts=card.slack_ts,
            topic_key="ticket:1",
        )

        self.ticks_reading(ThreadOf([reply(OWNER_SLACK_ID, "acknowledged")]))

        ask.refresh_from_db()
        assert ask.state == AskState.DELIVERED
        assert not ask.events.filter(ref_kind="owner_message").exists()

    def test_an_unreadable_reply_thread_records_a_defect_once_and_raises_no_chase(self) -> None:
        ask = self.drained_delivery_card_in_a_thread()

        self.ticks_reading(ThreadOf(MessagingReadRefusedError("conversations.replies", "D0OWNER", "not_in_channel")))

        defect = ask.events.get(kind=EventKind.THREAD_UNREADABLE)
        assert "not_in_channel" in defect.observed
        assert len(cards_of(ask)) == 1
