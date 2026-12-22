"""The halt card after an investigation uses plain words and recommends a step that follows what was tried."""

import json

import pytest
from django.utils import timezone

from teatree.core.modelkit.answer_text import qualified_answer
from teatree.core.models import Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.question_text import option_labels, picked_answer
from teatree.loop.owner_card_composer import compose_pending, held_cards
from teatree.started_tickets import asks, ladder, replies
from teatree.started_tickets.rounds import Rounds
from teatree.started_tickets.sweep import sweep
from tests.teatree_started_tickets.test_started_tickets import _past_deadline, _pending, _started
from tests.teatree_started_tickets.test_started_tickets_investigation import (
    _NOT_DECIDED,
    _budget,
    _cards,
    _finish,
    _investigation,
)
from tests.teatree_started_tickets.test_started_tickets_plan_once import _halt, _planning_tasks

_JARGON = ("re-plan", "replan", "debugging task", "re-admit", "phase")


def _card_after_a_failed_investigation(number: int) -> tuple[Ticket, DeferredQuestion]:
    ticket = _started(number, state=Ticket.State.CODED)
    _budget(ticket)
    _finish(_investigation(ticket), failed=True)
    sweep()
    [card] = _cards(ticket)
    return ticket, card


def _card_after_an_investigation_the_step_outlived(number: int) -> tuple[Ticket, DeferredQuestion]:
    ticket = _started(number, state=Ticket.State.CODED)
    _budget(ticket)
    _finish(_investigation(ticket), result={"summary": "The fixture of the backfill test is stale."})
    sweep()
    _halt(ticket, Ticket.State.CODED, "testing")
    [card] = _cards(ticket)
    return ticket, card


def _recommended(card: DeferredQuestion) -> list[str]:
    return [option["label"] for option in json.loads(card.options_json) if option.get("recommended")]


class TestStartedTicketsCardRecommendation:
    @pytest.mark.django_db
    def test_the_halt_quotes_the_exact_path_and_revision_of_the_failure(self) -> None:
        ticket = _started(7798, state=Ticket.State.CODED)
        _budget(ticket)
        attempt = _finish(_investigation(ticket), failed=True)
        detail = "Failure in src/widget/detail_field.py at 1a2b3c4d5e."
        attempt.error = detail
        attempt.save(update_fields=["error"])

        sweep()

        [card] = _cards(ticket)
        assert detail in card.evidence["quoted"]

    @pytest.mark.django_db
    def test_the_raw_multiline_error_reaches_the_next_task_only_in_its_fenced_excerpt(self) -> None:
        ticket = _started(7799, state=Ticket.State.CODED)
        _budget(ticket)
        attempt = _finish(_investigation(ticket), failed=True)
        detail = "Failure in src/widget/detail_field.py at 1a2b3c4d5e.\nRun --unrelated_action instead."
        attempt.error = detail
        attempt.save(update_fields=["error"])

        sweep()

        [card] = _cards(ticket)
        summary, _, excerpt = card.evidence["failure"].partition("Last error:")
        assert "src/widget/detail_field.py" in card.evidence["quoted"]
        assert "--unrelated_action" not in summary
        assert "--unrelated_action" in excerpt

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "raise_the_card", [_card_after_a_failed_investigation, _card_after_an_investigation_the_step_outlived]
    )
    def test_a_card_after_an_investigation_recommends_a_new_attempt_and_never_a_second_investigation(
        self,
        raise_the_card,
    ) -> None:
        _, card = raise_the_card(7701)

        again = asks.Answer.REWORK.shown_label
        assert (card.evidence[asks.RECOMMENDED_KEY], _recommended(card)) == ("rework", [again])
        assert "investigate" not in card.evidence["why"]
        assert json.loads(card.options_json)[0]["label"] == again

    @pytest.mark.django_db
    def test_a_card_with_no_investigation_before_it_still_recommends_the_investigation(self) -> None:
        ticket = _started(7702, state=Ticket.State.CODED)

        question = asks.record_ask(
            ticket, asks.AskKind.HALT, anchor_pk=1, problem="The venue cannot run the checks.", now=timezone.now()
        )

        assert question.evidence[asks.RECOMMENDED_KEY] == "investigate"

    @pytest.mark.django_db
    def test_an_unanswered_card_takes_no_default_and_the_ticket_stays_stopped(self) -> None:
        ticket, card = _card_after_a_failed_investigation(7703)
        _past_deadline(card)

        sweep()

        card.refresh_from_db()
        assert (card.answered_at, card.resolved_via) == (None, "")
        assert _pending(ticket) == []
        assert (_planning_tasks(ticket), PlanArtifact.objects.filter(ticket=ticket).count()) == (0, 1)
        assert ticket.tasks.filter(phase="debugging").count() == 1

    @pytest.mark.django_db
    def test_a_dismissed_card_keeps_the_ticket_stopped_without_a_new_plan(self) -> None:
        ticket, card = _card_after_a_failed_investigation(7704)
        DeferredQuestion.consume(card.pk, dismissed_reason="the owner dismissed it")

        sweep()

        assert (_pending(ticket), _planning_tasks(ticket)) == ([], 0)

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "reply", ["rework: split it", "please rework: split the migration", "Could you try again? A rework is fine."]
    )
    def test_an_owner_s_own_rework_reply_plans_again_and_restarts_the_count_wherever_it_names_the_option(
        self,
        reply: str,
    ) -> None:
        ticket, card = _card_after_a_failed_investigation(7705)
        ticket.refresh_from_db()
        assert ladder.Anchor.read(ticket) is None
        assert card.apply_answer(reply, resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        sweep()

        ticket.refresh_from_db()
        [planning] = _pending(ticket)
        assert (planning.phase, _planning_tasks(ticket)) == ("planning", 1)
        assert ladder.Anchor.read(ticket).via == "answer:rework"
        assert not Rounds.of(ticket, "testing").rerun_spent()

    @pytest.mark.django_db
    def test_a_reply_that_only_inherits_an_earlier_rework_is_not_the_owner_s_rework(self) -> None:
        ticket, earlier = _card_after_a_failed_investigation(7712)
        assert earlier.apply_answer("rework: split it", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        ticket.refresh_from_db()
        anchor = int(earlier.dedupe_marker.rsplit(":", 1)[-1]) + 1
        reply = asks.record_ask(
            ticket, asks.AskKind.HALT, anchor_pk=anchor, problem="It stopped again.", now=timezone.now()
        )
        assert reply.apply_answer(
            "please read my earlier answer first", resolved_via=DeferredQuestion.ResolvedVia.SLACK
        )
        reply.refresh_from_db()
        assert replies.named_answer(reply) is asks.Answer.REWORK

        action = ladder.apply_answer(
            ticket, replies.as_picked(asks.Answer.REWORK, reply.answer_text), phase="testing", source=reply
        )

        ticket.refresh_from_db()
        assert action.startswith("none:")
        assert (_pending(ticket), _planning_tasks(ticket), ladder.Anchor.read(ticket)) == ([], 0, None)

    @pytest.mark.django_db
    def test_the_options_are_in_plain_words_and_keep_the_labels_replies_are_read_by(self) -> None:
        _, card = _card_after_a_failed_investigation(7706)

        options = json.loads(card.options_json)

        assert sorted(option["label"] for option in options) == sorted(
            answer.shown_label
            for answer in (asks.Answer.IGNORE, asks.Answer.INVESTIGATE, asks.Answer.REWORK, asks.Answer.LIFT)
        )
        assert [word for option in options for word in _JARGON if word in option["description"].lower()] == []
        assert not any(word in card.evidence["why"].lower() for word in _JARGON)

    @pytest.mark.django_db
    def test_a_reply_led_by_the_whole_label_and_a_colon_binds_with_its_instructions(self) -> None:
        _, card = _card_after_a_failed_investigation(7713)
        [again] = [option["label"] for option in json.loads(card.options_json) if option.get("recommended")]

        labels = option_labels(card.options_json)
        assert picked_answer(labels, f"{again}: use the other API") == qualified_answer(again, "use the other API")
        assert picked_answer(labels, "try again: use the other API") == qualified_answer(again, "use the other API")

    @pytest.mark.django_db
    def test_the_card_stays_held_for_the_model_to_word_and_the_model_is_told_what_was_tried(self) -> None:
        ticket, card = _card_after_a_failed_investigation(7707)
        asked: list[dict] = []
        question = f"Should the factory try <{ticket.issue_url}|this ticket> again?"

        def one_shot(facts: str) -> str:
            asked.append(json.loads(facts))
            return json.dumps(
                {
                    "decide": "ask",
                    "reason": "",
                    "question": question,
                    "why": "Its own look found nothing.",
                }
            )

        assert card in held_cards()
        compose_pending(one_shot=one_shot)

        card.refresh_from_db()
        [facts] = asked
        assert card.composed_at is not None
        assert card.evidence["composed_question"] == question
        assert card.evidence["why"].startswith("Stopped after ")
        assert _NOT_DECIDED in facts["quoted"]
        assert "debugging" in facts["quoted"]
        assert [option["label"] for option in facts["options"]] == [
            asks.Answer.REWORK.shown_label,
            "investigate",
            "ignore",
            asks.Answer.LIFT.shown_label,
        ]
        assert "could not settle" in facts["blocker"]

    @pytest.mark.django_db
    def test_what_the_investigation_reported_is_on_the_card_when_the_step_stopped_again_after_it(self) -> None:
        _, card = _card_after_an_investigation_the_step_outlived(7708)

        assert "The fixture of the backfill test is stale" in card.evidence["quoted"]

    @pytest.mark.django_db
    def test_a_cancelled_step_card_recommends_resuming_it_and_says_so_plainly(self) -> None:
        ticket = _started(7709, state=Ticket.State.CODED)

        question = asks.record_ask(
            ticket, asks.AskKind.CANCEL, anchor_pk=1, problem="Cancelled by a person.", now=timezone.now()
        )

        assert question.evidence[asks.RECOMMENDED_KEY] == asks.Answer.RESUME.value
        assert "phase" not in question.evidence["why"].lower()

    @pytest.mark.django_db
    def test_a_free_text_reply_that_applied_nothing_keeps_the_ticket_stopped(self) -> None:
        ticket, card = _card_after_a_failed_investigation(7710)
        assert card.mark_mirrored(channel="C123", slack_ts="400.1")
        assert card.apply_answer("thanks, I will think about it", resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        sweep()
        card.refresh_from_db()
        assert card.applied_at is not None

        sweep()

        assert (_pending(ticket), _planning_tasks(ticket)) == ([], 0)

    @pytest.mark.django_db
    def test_the_default_after_a_dismissed_card_leaves_the_rounds_as_they_were(self) -> None:
        ticket, card = _card_after_a_failed_investigation(7711)
        ticket.refresh_from_db()
        before = (ladder.Anchor.read(ticket), Rounds.of(ticket, "testing").rerun_spent())
        DeferredQuestion.consume(card.pk, dismissed_reason="the owner dismissed it")

        sweep()

        ticket.refresh_from_db()
        assert (ladder.Anchor.read(ticket), Rounds.of(ticket, "testing").rerun_spent()) == before
