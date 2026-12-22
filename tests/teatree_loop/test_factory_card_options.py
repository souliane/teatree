# test-path: cross-cutting — the decision outcomes of card producers across the factory's packages, in one place.
"""Exercise decision outcomes on factory producers and stored merge cards."""

import json
from collections.abc import Callable
from dataclasses import replace
from unittest.mock import patch

import pytest
from django.db import transaction
from django.test import TestCase
from django.utils import timezone

from teatree.agents.coordinator_capabilities import DISCARD, ask_about_danger
from teatree.core.answering.held_call import HeldCall
from teatree.core.answering.owner_actions import carry_out_owner_actions
from teatree.core.factory import held_review_card
from teatree.core.gates.gate_escape_request import request_owner_escape
from teatree.core.models import ConsolidatedMemory, CriticDispatch, DeferredQuestion, PullRequest, Task, Ticket
from teatree.core.models.attempt_cap_lift import admin_lifts
from teatree.core.models.deferred_question import DeferredQuestionAudit
from teatree.core.models.dream_gap_ledger import pending_entries
from teatree.core.models.gate_escape import GateEscape
from teatree.core.models.live_post_approval import LivePostApproval
from teatree.core.models.on_behalf_approval import OnBehalfApproval
from teatree.core.models.per_head_claim import MAX_DISPATCH_ATTEMPTS
from teatree.core.overlays.repo_ownership import CORE_OVERLAY_NAME
from teatree.core.review.owner_waits import ask_owner_to_approve_post
from teatree.loops import preset_transitions
from teatree.merge_critic.critic_refusals import _ask_once, apply_run_again_answers
from teatree.merge_critic.critic_retry import ParkedCritic
from teatree.owner_asks.planning_questions import PlanningAnswerScanner
from teatree.started_tickets import asks, ladder
from teatree.ticket_intake import intake_start_gate
from teatree.types import AdminCardKind, question_card_kind
from tests._admin_merge_kit import answer_merge_card
from tests._card_options import check_offered_choices
from tests._label_events_kit import COLLEAGUE, OWNER, registry
from tests._owner_channel import tap_on_slack
from tests.factories import planned_ticket
from tests.teatree_approvals.test_merge_ask import _card as merge_card
from tests.teatree_core.factory.test_held_review_card import _held
from tests.teatree_core.factory.test_recipe_command import _score, _score_json
from tests.teatree_core.gates.test_gate_escape_request import _scope
from tests.teatree_core.intake.test_start_card_answered_in_words import _resident_coordinator
from tests.teatree_loops.dream.test_lesson_digest import UMBRELLA, _answer, _digests, _pass
from tests.teatree_owner_asks.test_planning_questions import question_for
from tests.teatree_started_tickets.test_started_tickets_card_recommendation import _card_after_a_failed_investigation
from tests.teatree_started_tickets.test_started_tickets_halt_order import _cancel, _started
from tests.teatree_ticket_intake.test_intake_start_gate import walk_offered_start_options

type CheckOption = Callable[[str], None]


def _walk(kind: AdminCardKind, card: DeferredQuestion, check: CheckOption) -> None:
    assert question_card_kind(card) is kind
    check_offered_choices(card, check)


def _answered(card: DeferredQuestion, choice: str) -> DeferredQuestion:
    answer = card.apply_answer(choice, resolved_via=DeferredQuestion.ResolvedVia.SLACK)
    assert answer is not None
    DeferredQuestionAudit.objects.create(
        question=answer, action="answered", resolver_id="slack:U0A", answer_text=choice
    )
    return answer


def _credential(kind: AdminCardKind) -> None:
    scope = _scope()
    card = request_owner_escape(scope)

    def check(label: str) -> None:
        assert tap_on_slack(card, label)
        carry_out_owner_actions()
        match label:
            case "Approve":
                assert GateEscape.objects.consume_human(scope) is not None
                assert GateEscape.objects.consume_human(scope) is None
            case "Decline":
                assert not GateEscape.objects.exists()
            case _:
                pytest.fail(f"No gate exception outcome for {label}")

    _walk(kind, card, check)


def _money(kind: AdminCardKind) -> None:
    request = PullRequest.objects.create(
        ticket=Ticket.objects.create(overlay=CORE_OVERLAY_NAME, short_description="Export reports"),
        url="https://github.com/example/widgets/pull/42",
        repo="example/widgets",
        iid="42",
    )
    dispatch = CriticDispatch.objects.create(ticket=request.ticket, attempts=MAX_DISPATCH_ATTEMPTS)
    _ask_once(
        ParkedCritic(dispatch.pk, "a" * 40, dispatch.attempts, 0, None, "A required fact was missing"), request.url
    )
    card = DeferredQuestion.owner_pending().get()

    def check(label: str) -> None:
        _answered(card, label)
        match label:
            case "Run it again":
                assert apply_run_again_answers() == 1
                dispatch.refresh_from_db()
                assert dispatch.attempts == 0
                assert apply_run_again_answers() == 0
            case "Not now":
                assert apply_run_again_answers() == 0
                dispatch.refresh_from_db()
                assert dispatch.attempts == MAX_DISPATCH_ATTEMPTS
            case _:
                pytest.fail(f"No critic outcome for {label}")

    _walk(kind, card, check)


def _live_post(kind: AdminCardKind) -> None:
    request = PullRequest.objects.create(
        ticket=Ticket.objects.create(overlay=CORE_OVERLAY_NAME, short_description="Export reports"),
        url="https://github.com/example/widgets/pull/42",
        repo="example/widgets",
        iid="42",
    )
    review = f"{request.url}/reviews/42"
    card = ask_owner_to_approve_post(request.url, review_url=review)
    assert card is not None

    def check(label: str) -> None:
        assert label in {"Approve separately", "Keep it draft"}, f"No live-post outcome for {label}"
        assert tap_on_slack(card, label)
        assert ask_owner_to_approve_post(request.url, review_url=review) == card
        assert not LivePostApproval.objects.exists()

    _walk(kind, card, check)


def _held_operation(kind: AdminCardKind) -> None:
    coordinator = _resident_coordinator(CORE_OVERLAY_NAME)
    operation = HeldCall.of("Bash", {"command": "git branch -D draft"}, "/work")
    assert operation is not None
    ask_about_danger(coordinator.pk, "discard", replace(DISCARD, operation=operation))
    card = DeferredQuestion.owner_pending().get()

    def check(label: str) -> None:
        assert tap_on_slack(card, label)
        match label:
            case "Run it once":
                child = coordinator.child_tasks.get()
                assert operation.release_for(child.pk)
                assert not operation.release_for(child.pk)
            case "Do not run it":
                assert not coordinator.child_tasks.exists()
                assert not operation.release_for(coordinator.pk)
            case _:
                pytest.fail(f"No held operation outcome for {label}")

    _walk(kind, card, check)


def _recipe(kind: AdminCardKind) -> None:
    _score("--record")
    card = DeferredQuestion.owner_pending().get()

    def check(label: str) -> None:
        assert label in {"Approve", "Keep the current recipe"}, f"No recipe outcome for {label}"
        assert tap_on_slack(card, label)
        assert json.loads(_score_json())["recipe_approved"] is (label == "Approve")

    _walk(kind, card, check)


def _held_review(kind: AdminCardKind) -> None:
    ticket = _held(hours_ago=48)
    card = held_review_card.ask_about_overdue_holds(timezone.now())
    assert card is not None

    def check(label: str) -> None:
        assert label in {"Ship them", "Code them again"}, f"No held-review outcome for {label}"
        _answered(card, label)
        assert held_review_card.admin_chose_to_ship(ticket) is (label == "Ship them")
        assert held_review_card.admin_chose_to_recode(ticket) is (label == "Code them again")

    _walk(kind, card, check)


def _planning(kind: AdminCardKind) -> None:
    ticket = planned_ticket(
        overlay=CORE_OVERLAY_NAME, short_description="Export archived reports", state=Ticket.State.WORK_STARTED
    )
    card = question_for(ticket)
    planner = Task.objects.create(
        ticket=ticket, session=card.task_session, phase="planning", status=Task.Status.COMPLETED
    )

    def check(label: str) -> None:
        _answered(card, label)
        [signal] = PlanningAnswerScanner().scan()
        assert signal.payload["replanned"]
        assert label in planner.child_tasks.get().execution_reason

    _walk(kind, card, check)


def _start(kind: AdminCardKind) -> None:
    registry(OWNER, COLLEAGUE)
    assert kind == AdminCardKind.START
    with (
        patch("teatree.core.admission.measured_runtime.recorded_count", return_value=3),
        patch.object(intake_start_gate, "close_issue_not_planned", return_value=""),
    ):
        walk_offered_start_options()


def _merge(kind: AdminCardKind) -> None:
    card = merge_card()

    def check(label: str) -> None:
        answer_merge_card(card, label)
        if label == "merge":
            assert OnBehalfApproval.objects.filter(action="approve").exists()
        else:
            assert label == "hold"
            assert DeferredQuestion.owner_pending().filter(dedupe_marker__endswith=":why").exists()

    _walk(kind, card, check)


def _dream(kind: AdminCardKind) -> None:
    umbrella = Ticket.objects.create(issue_url=UMBRELLA, overlay="t3-teatree")
    _pass("exports")
    [card] = _digests()

    def check(label: str) -> None:
        _answer(card, label)
        umbrella.refresh_from_db()
        match label:
            case "apply":
                assert [entry["gap_key"] for entry in pending_entries(umbrella)] == ["exports"]
            case "skip":
                assert (
                    ConsolidatedMemory.objects.get(cluster_key="exports").disposition
                    == ConsolidatedMemory.Disposition.USER_SPECIFIC_KEEP
                )
            case "edit":
                assert DeferredQuestion.owner_pending().get().pk != card.pk
            case _:
                pytest.fail(f"No lesson outcome for {label}")

    _walk(kind, card, check)


def _stopped(kind: AdminCardKind) -> None:
    ticket, card = _card_after_a_failed_investigation(138)
    phase = "testing"

    def check(label: str) -> None:
        ticket.refresh_from_db()
        answer = _answered(card, label)
        action = ladder.apply_answer(ticket, label, phase=phase, source=answer)
        ticket.refresh_from_db()
        match asks.read_answer(label):
            case asks.Answer.IGNORE:
                assert ticket.state == Ticket.State.IGNORED
            case asks.Answer.LIFT:
                assert admin_lifts(ticket, phase)
            case asks.Answer.REWORK:
                assert action.startswith("scheduled planning task")
            case asks.Answer.INVESTIGATE:
                assert action.startswith("scheduled debugging task")
            case asks.Answer.RESUME:
                assert action.startswith(f"resumed {phase} in task")
            case _:
                pytest.fail(f"No stopped-ticket outcome for {label}")

    _walk(kind, card, check)
    ticket = _started(5776, state=Ticket.State.PLAN_RECORDED)
    cancelled = _cancel(ticket)
    card = asks.record_ask(ticket, asks.AskKind.CANCEL, anchor_pk=cancelled.pk, problem="The step was cancelled.")
    phase = "coding"
    _walk(kind, card, check)


def _notice(kind: AdminCardKind) -> None:
    with patch.object(preset_transitions, "notify_user") as notify:
        preset_transitions._post_switch_line(None, timezone.now(), by_a_person=True)
    assert notify.call_args.kwargs["idempotency_key"].startswith(kind)
    assert not DeferredQuestion.objects.exists()


@pytest.mark.moved_suite
@pytest.mark.dream_approval
@pytest.mark.usefixtures("factory_scene")
class TestFactoryCardOptions(TestCase):
    def test_the_recorded_choices_reach_their_readers(self) -> None:
        scenarios = (
            (_start, AdminCardKind.START),
            (_planning, AdminCardKind.PLANNING),
            (_merge, AdminCardKind.MERGE_ASK),
            (_dream, AdminCardKind.DREAM_LESSON),
            (_notice, AdminCardKind.PRESET_CHANGE),
            (_stopped, AdminCardKind.STOPPED_TICKET),
            (_credential, AdminCardKind.CREDENTIALS),
            (_money, AdminCardKind.MONEY_OR_PLAN),
            (_live_post, AdminCardKind.PUBLIC_POST),
            (_held_operation, AdminCardKind.IRREVERSIBLE),
            (_recipe, AdminCardKind.ARCHITECTURE),
            (_held_review, AdminCardKind.PRODUCT_SCOPE),
        )
        assert {kind for _, kind in scenarios} == set(AdminCardKind)
        for exercise, kind in scenarios:
            with self.subTest(producer=exercise.__name__), transaction.atomic():
                exercise(kind)
                transaction.set_rollback(True)
