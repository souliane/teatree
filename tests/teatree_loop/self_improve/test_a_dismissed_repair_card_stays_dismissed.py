"""The start card of a repair the monitor filed stays dismissed once a person dismissed it, until its facts change.

Such a card is asked only where the deployment keeps the monitor off its own findings. The owner dismisses through the
coordinator, which runs ``questions dismiss`` and names itself as the resolver. Each tick the monitor may find the same
kind of fault again and the start sweep runs; neither may raise the ask again.
"""

import datetime as dt
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.answering.question_dismissal import dismiss_each
from teatree.core.factory.phase_task_mint import create_phase_task
from teatree.core.intake import ticket_assessment, ticket_start_approval
from teatree.core.intake.ticket_repos import record_ticket_repos
from teatree.core.modelkit.phases import TICKET_ASSESSING_PHASE
from teatree.core.models import DeferredQuestion, Task, Ticket
from teatree.core.models.ticket_wanted_record import WantedVerdict, record_verdict
from teatree.deployment_mode import OFF, SELF_IMPROVE_ACT_SETTING
from teatree.loop.self_improve import ActionRung, record_firing, run_action_ladder
from tests.teatree_loop.self_improve.test_action_ladder import _report
from tests.test_deployment_mode import deployed

pytestmark = pytest.mark.real_start_gate

DETECTOR = "pressure_incident"


def _checked(ticket: Ticket, *, key: str, facts: object) -> None:
    """The check before asking as it runs: a task on the ticket that serves the card, finished, and its verdict."""
    task = create_phase_task(ticket, phase=TICKET_ASSESSING_PHASE, agent_id=ticket_assessment.AGENT_ID, reason="check")
    Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)
    record_verdict(ticket, WantedVerdict(verdict="WORK", still_needed="yes", key=key))


def _find(fault: str) -> None:
    """The monitor finds one fault of the detector's kind, with enough evidence to file its repair."""
    dedup_key = f"{DETECTOR}::{fault}"
    record_firing(_report(detector=DETECTOR, dedup_key=dedup_key), action=ActionRung.SLACK)
    run_action_ladder(_report(detector=DETECTOR, dedup_key=dedup_key, state_hash_value="h2"))


def _pending() -> list[DeferredQuestion]:
    return list(
        DeferredQuestion.objects.filter(
            dedupe_marker__startswith=ticket_start_approval.MARKER, answered_at__isnull=True, dismissed_at__isnull=True
        )
    )


def _dismiss_on_the_owners_word() -> DeferredQuestion:
    [card] = _pending()
    outcome = dismiss_each(
        [card.pk], reason="the owner dismissed it", resolver_id="coordinator", direct_owner=True, dispatched=False
    )
    assert outcome.dismissed == [card.pk]
    return DeferredQuestion.objects.get(pk=card.pk)


def _a_day_on(card: DeferredQuestion) -> None:
    """Move the dismissal, and the last read of its facts, back a day and an hour."""
    earlier = timezone.now() - dt.timedelta(hours=25)
    card.refresh_from_db()
    card.evidence.pop(ticket_start_approval.FACTS_READ_KEY, None)
    DeferredQuestion.objects.filter(pk=card.pk).update(dismissed_at=earlier, evidence=card.evidence)


class TestADismissedRepairCardStaysDismissed(TestCase):
    def setUp(self) -> None:
        self.enterContext(deployed({SELF_IMPROVE_ACT_SETTING: OFF}))
        self.enterContext(patch.object(ticket_assessment, "_dispatch", _checked))
        _find("task-1")
        [self.ticket] = Ticket.objects.all()
        record_ticket_repos(self.ticket, ["app"])
        ticket_start_approval.sweep()
        assert len(_pending()) == 1

    def test_the_next_tick_raises_nothing_after_the_owner_dismissed_it(self) -> None:
        _dismiss_on_the_owners_word()

        ticket_start_approval.sweep()

        assert _pending() == []

    def test_the_same_fault_found_again_joins_the_dismissed_ask_and_raises_nothing(self) -> None:
        _dismiss_on_the_owners_word()

        _find("task-2")
        ticket_start_approval.sweep()

        assert _pending() == []
        assert list(Ticket.objects.all()) == [self.ticket]

    def test_a_day_on_with_the_same_facts_it_stays_dismissed_and_new_facts_raise_one_card(self) -> None:
        dismissed = _dismiss_on_the_owners_word()

        _a_day_on(dismissed)
        ticket_start_approval.sweep()
        assert _pending() == []

        self.ticket.merge_extra(set_keys={"issue_title": "The pressure incident now stops every e2e run"})
        ticket_start_approval.sweep()
        assert _pending() == []

        _a_day_on(dismissed)
        ticket_start_approval.sweep()
        ticket_start_approval.sweep()
        [card] = _pending()
        assert card.evidence["material"] != dismissed.evidence["material"]
