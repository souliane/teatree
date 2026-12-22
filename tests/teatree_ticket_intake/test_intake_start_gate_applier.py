"""The owner's start or skip is applied when it is recorded, without waiting for the started-tickets sweep."""

from collections.abc import Iterator
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from teatree.core.answering.appliers import OutsideWriteWindow, apply_answered, registered_appliers
from teatree.core.models import ImplementedIssueMarker, Ticket
from teatree.core.models.acting_admin import acting_admin_for
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.loop.question_binding import BoundAnswer, apply_bound_answer
from teatree.loop.question_binding_outcomes import TypedIn
from teatree.ops.models import Operator
from teatree.ticket_intake import intake_start_gate as gate
from tests._label_events_kit import COLLEAGUE, OWNER, registry
from tests._start_card_kit import start_card, with_recorded_refine

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("factory_scene")]

_BOT = "factory-bot"
_URL = "https://gitlab.com/example-group/tooling/billingapi/-/issues/1"


@pytest.fixture(autouse=True)
def _no_forge_close() -> Iterator[None]:
    with patch("teatree.ticket_intake.intake_start_gate.close_issue_not_planned", return_value=""):
        yield


@pytest.fixture(autouse=True)
def _operators_and_room_to_claim() -> Iterator[None]:
    registry(OWNER, COLLEAGUE)
    Operator.objects.create(gitlab_handle="second-admin", slack_id="U0SECONDADMIN", role="admin")
    with (
        patch("teatree.core.intake.concurrency.INTAKE_TICKET_BUDGET", 3),
        patch("teatree.owner_asks.question_answers._delivered_to_id", return_value="U0OWNER"),
        patch("teatree.started_tickets.sweep.sweep") as sweep,
    ):
        yield
    sweep.assert_not_called()


def _start_card() -> DeferredQuestion:
    issue = {
        "web_url": _URL,
        "title": "Export button does nothing",
        "description": "The export button on the report page does nothing in Safari. Steps are below.",
        "labels": ["backend"],
    }
    return start_card(issue, requester=_BOT)


class TestTheStartGateIsARegisteredApplier:
    def test_its_marker_prefix_is_registered(self) -> None:
        assert registered_appliers()[gate.START_PREFIX] == OutsideWriteWindow(gate.apply_answer_row)


class TestAnOwnerAnswerIsAppliedAtOnce:
    def test_a_never_bound_from_slack_is_applied_by_the_answer_seam(self) -> None:
        card = _start_card()

        assert apply_bound_answer(
            BoundAnswer(question=card, answer="never", answered_by="U0OWNER", typed_in=TypedIn.CHAT)
        )

        card.refresh_from_db()
        assert card.applied_at is not None
        assert ImplementedIssueMarker.objects.get(issue_url=_URL).state == ImplementedIssueMarker.State.DECLINED
        assert gate.apply_answers() == 0

    def test_a_start_by_a_second_admin_makes_him_the_admin_who_acts_for_the_new_ticket(self) -> None:
        card = _start_card()

        assert apply_bound_answer(
            BoundAnswer(question=card, answer="start", answered_by="U0SECONDADMIN", typed_in=TypedIn.CHAT)
        )

        card.refresh_from_db()
        assert acting_admin_for(card) == "slack:U0SECONDADMIN"
        assert acting_admin_for(Ticket.objects.get(issue_url=_URL)) == "slack:U0SECONDADMIN"

    def test_the_started_ticket_keeps_talking_in_the_start_card_thread(self) -> None:
        card = _start_card()
        assert card.mark_mirrored(channel="C0ADMINCARDS", slack_ts="1800000000.000100")

        assert apply_bound_answer(
            BoundAnswer(question=card, answer="start", answered_by="U0SECONDADMIN", typed_in=TypedIn.CHAT)
        )

        thread = Ticket.objects.get(issue_url=_URL).dm_thread
        assert (thread.channel, thread.root_ts) == ("C0ADMINCARDS", "1800000000.000100")

    def test_a_start_recorded_elsewhere_is_applied_by_the_recovery_drain(self) -> None:
        card = _start_card()
        card.apply_answer("start", resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        assert apply_answered() == 1

        card.refresh_from_db()
        assert card.applied_at is not None
        assert apply_answered() == 0

    def test_a_refine_is_handed_over_by_the_answer_seam_outside_any_transaction(self) -> None:
        card = with_recorded_refine(_start_card())
        assert card.mark_mirrored(channel="D0OWNER", slack_ts="1800000000.000100")
        card.apply_answer("refine", resolved_via=DeferredQuestion.ResolvedVia.SLACK)

        with patch(
            "teatree.ticket_intake.intake_refine_dispatch.open_refine_conversation", return_value=SimpleNamespace(pk=7)
        ) as opened:
            assert apply_answered() == 1
            assert gate.apply_answers() == 0

        opened.assert_called_once()
        card.refresh_from_db()
        assert card.applied_at is not None

    def test_a_never_with_the_owners_words_after_it_still_skips_the_issue(self) -> None:
        card = _start_card()

        assert apply_bound_answer(
            BoundAnswer(question=card, answer="never\nnot this sprint", answered_by="U0OWNER", typed_in=TypedIn.CHAT)
        )

        assert ImplementedIssueMarker.objects.get(issue_url=_URL).state == ImplementedIssueMarker.State.DECLINED

    def test_an_answer_the_policy_gave_is_still_not_applied(self) -> None:
        card = _start_card()
        card.apply_answer("never", resolved_via=DeferredQuestion.ResolvedVia.POLICY)

        assert apply_answered() == 0

        card.refresh_from_db()
        assert card.applied_at is None
        assert not ImplementedIssueMarker.objects.filter(issue_url=_URL).exists()
