"""``check_escalation_requests`` — a card that keeps failing to compose must FAIL loud, never retry in silence."""

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.cli.doctor.checks_escalation import check_escalation_requests
from teatree.core.escalation.raise_card import EscalationFacts, SituationKind, raise_card
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models import DeferredQuestion, EscalationRequest, Task
from teatree.core.models.pending_pull_request import MAX_ESCALATION_ATTEMPTS, STUCK_TASK_AGE, UNAUDITED_MERGE_KIND
from teatree.loop.owner_card_composer import (
    MAX_COMPOSE_FAILURES,
    NO_CARD_REASON,
    Failed,
    ModelTurnError,
    compose_pending,
    settle,
)
from tests._owner_channel import OWNER_CARD
from tests.factories import TicketFactory


def _dispatch_one(ticket) -> EscalationRequest:
    facts = EscalationFacts(
        situation_kind=SituationKind.PENDING_PR_STUCK,
        dedupe_marker=f"pending-pr-stuck:{ticket.pk}",
        checked=("The pull request is still owed.",),
        blocker="Only you can stop reminders while a pull request is still owed.",
        subject=f"pending-pr:{ticket.pk}",
        ticket=ticket,
    )
    raise_card(facts, decision=AdminDecision.IRREVERSIBLE)
    return EscalationRequest.objects.get(dedupe_marker=facts.dedupe_marker)


class EscalationRequestDoctorCheckTestCase(TestCase):
    @pytest.fixture(autouse=True)
    def _inject_fixtures(self, capsys: pytest.CaptureFixture[str]) -> None:
        self._capsys = capsys

    def test_no_requests_pass(self) -> None:
        assert check_escalation_requests() is True

    def test_a_fresh_request_passes_while_the_ceiling_still_has_room(self) -> None:
        request = _dispatch_one(TicketFactory())
        for _ in range(MAX_ESCALATION_ATTEMPTS - 1):
            request.record_rejected_composition(error="rejected: carries internal shorthand")

        assert check_escalation_requests() is True

    def test_a_request_past_the_ceiling_fails_loud_naming_the_request_and_cause(self) -> None:
        request = _dispatch_one(TicketFactory())
        for _ in range(MAX_ESCALATION_ATTEMPTS):
            request.record_rejected_composition(error="rejected: carries internal shorthand")

        assert check_escalation_requests() is False

        out = self._capsys.readouterr().out
        assert "FAIL" in out
        assert str(request.pk) in out
        assert "rejected: carries internal shorthand" in out

    def test_a_recorded_request_never_counts_toward_the_ceiling(self) -> None:
        request = _dispatch_one(TicketFactory())
        for _ in range(MAX_ESCALATION_ATTEMPTS):
            request.record_rejected_composition(error="rejected")
        request.mark_recorded()

        assert check_escalation_requests() is True

    def test_an_old_request_with_a_freshly_redispatched_task_does_not_fail(self) -> None:
        """A re-dispatch keeps the same request row — its OWN age must never gate the check."""
        request = _dispatch_one(TicketFactory())
        EscalationRequest.objects.filter(pk=request.pk).update(created_at=timezone.now() - 2 * STUCK_TASK_AGE)

        assert check_escalation_requests() is True

    def test_a_task_stuck_un_admitted_past_the_age_ceiling_fails_loud(self) -> None:
        request = _dispatch_one(TicketFactory())
        composing_task = request.task
        assert composing_task is not None
        Task.objects.filter(pk=composing_task.pk).update(created_at=timezone.now() - 2 * STUCK_TASK_AGE)

        assert check_escalation_requests() is False

        out = self._capsys.readouterr().out
        assert "FAIL" in out
        assert str(request.pk) in out

    def test_an_owner_card_the_composer_gave_up_on_fails_loud(self) -> None:
        row = DeferredQuestion.record("Template question?", dedupe_marker="t:1", card=OWNER_CARD)
        for _ in range(MAX_COMPOSE_FAILURES):
            settle(row, Failed("the model returned no JSON object"))

        assert check_escalation_requests() is False

        out = self._capsys.readouterr().out
        assert f"owner card {row.pk}" in out
        assert "the model returned no JSON object" in out

    def test_the_doctor_names_the_cause_a_model_turn_reported(self) -> None:
        row = DeferredQuestion.record("Template question?", dedupe_marker="t:cause", card=OWNER_CARD)

        def fail(_facts: str) -> str:
            message = "error_result: not_logged_in"
            raise ModelTurnError(message)

        for _ in range(MAX_COMPOSE_FAILURES):
            compose_pending(limit=1, one_shot=fail)

        assert check_escalation_requests() is False

        out = self._capsys.readouterr().out
        assert f"owner card {row.pk}" in out
        assert "error_result: not_logged_in" in out

    def test_an_already_posted_card_the_composer_gave_up_on_fails_loud_too(self) -> None:
        row = DeferredQuestion.record(
            "Template question?",
            dedupe_marker="t:posted",
            card=OWNER_CARD,
            slack_channel="D1",
            slack_ts="1700000000.000100",
        )
        for _ in range(MAX_COMPOSE_FAILURES):
            settle(row, Failed("the model returned no JSON object"))

        assert check_escalation_requests() is False

        assert f"owner card {row.pk}" in self._capsys.readouterr().out

    def test_a_card_with_no_structured_card_is_named_as_unwordable_not_as_retried(self) -> None:
        row = DeferredQuestion.objects.create(question="legacy?", audience=DeferredQuestion.Audience.ADMIN_QUESTION)
        for _ in range(MAX_COMPOSE_FAILURES):
            settle(row, Failed(NO_CARD_REASON))

        assert check_escalation_requests() is False

        out = self._capsys.readouterr().out
        assert f"owner card {row.pk} carries no structured card" in out
        assert "retried hourly" not in out

    def test_a_request_past_the_ceiling_says_it_is_still_retried_hourly(self) -> None:
        ticket = TicketFactory()
        request = EscalationRequest.objects.create(
            situation_kind="pending-pr-stuck", dedupe_marker="m:1", decision="irreversible", ticket=ticket
        )
        for _ in range(MAX_ESCALATION_ATTEMPTS):
            request.record_rejected_composition(error="the composing task failed")

        assert check_escalation_requests() is False

        assert "tried again once an hour" in self._capsys.readouterr().out

    def test_an_unaudited_merge_alert_the_owner_has_not_received_fails_loud_until_it_is_sent(self) -> None:
        alert = EscalationRequest.objects.create(
            situation_kind=UNAUDITED_MERGE_KIND,
            dedupe_marker=f"{UNAUDITED_MERGE_KIND}:bbbbbbbbbbbb",
            decision="",
            private_context={"signal": {"slug": "acme/widget", "pr_id": 17, "url": "https://example.test/pull/17"}},
        )
        assert check_escalation_requests() is True

        alert.record_rejected_composition(error="the model could not word the alert")

        assert check_escalation_requests() is False
        out = self._capsys.readouterr().out
        assert "unaudited-merge alert for acme/widget#17" in out
        assert "https://example.test/pull/17" in out
        alert.mark_recorded()
        assert check_escalation_requests() is True

    def test_a_card_still_inside_its_attempts_does_not_fail_the_check(self) -> None:
        row = DeferredQuestion.record("Template question?", dedupe_marker="t:1", card=OWNER_CARD)
        settle(row, Failed("the model returned no JSON object"))

        assert check_escalation_requests() is True
