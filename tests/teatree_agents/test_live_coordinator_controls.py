"""Which phases the coordinating run may steer: each is a real phase, and none is one whose actions are gated."""

import json
from io import StringIO
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.agents.live_client import LiveClient
from teatree.agents.live_coordinator_controls import STEERABLE_TARGET_PHASES, target_refusal
from teatree.core.modelkit.phase_tools import VERDICT_REVIEW_PHASES
from teatree.core.modelkit.phases import (
    ANSWERING_PHASES,
    COORDINATING_PHASE,
    KNOWN_PHASES,
    RETIRING_PHASES,
    REVIEW_PHASES,
)
from teatree.core.models import Task
from tests.factories import SessionFactory, TicketFactory


def test_every_steerable_phase_is_a_known_phase() -> None:
    assert STEERABLE_TARGET_PHASES <= KNOWN_PHASES


def test_the_steerable_phases_are_planning_and_the_implementing_phases() -> None:
    assert {"planning", "coding", "testing", "e2e", "debugging"} <= STEERABLE_TARGET_PHASES


def test_no_steerable_phase_reviews_ships_merges_or_answers() -> None:
    gated = REVIEW_PHASES | VERDICT_REVIEW_PHASES | RETIRING_PHASES | ANSWERING_PHASES
    assert not STEERABLE_TARGET_PHASES & gated


@pytest.mark.parametrize("phase", sorted(STEERABLE_TARGET_PHASES))
def test_a_steerable_phase_takes_text(phase: str) -> None:
    assert target_refusal("live.steer", 7, phase) is None


@pytest.mark.parametrize("method", ["live.steer", "live.follow_up", "live.pause", "live.resume"])
def test_a_coordinating_task_takes_no_control(method: str) -> None:
    assert target_refusal(method, 7, COORDINATING_PHASE) is not None


class TestAPauseReceiptNamesTheTask(TestCase):
    def test_the_receipt_carries_the_tickets_title_and_link(self) -> None:
        ticket = TicketFactory(issue_url="https://example.com/issues/11", extra={"issue_title": "Board export"})
        task = Task.objects.create(ticket=ticket, session=SessionFactory(ticket=ticket), phase="coding")
        receipt = {"command_id": "p-1", "task": task.pk, "outcome": "paused", "code": None, "mode": "active"}
        output = StringIO()

        with patch.object(LiveClient, "pause", return_value={**receipt, "accepted_at": "now"}):
            call_command("live", "pause", str(task.pk), "--command-id", "p-1", "--json", stdout=output)

        named = json.loads(output.getvalue())
        assert (named["title"], named["link"]) == ("Board export", "https://example.com/issues/11")
