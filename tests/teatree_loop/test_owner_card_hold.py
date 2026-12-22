"""A held owner card goes to a coordinator for each hold; a refused coordinator start is said once, not every pass."""

import json
from unittest.mock import patch

from django.test import TestCase

from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models import DeferredQuestion
from teatree.core.models.errors import TaskMintRefusedError
from teatree.loop.owner_card_composer import compose_pending, compose_row, settle
from teatree.loop.owner_card_hold import route_held_cards
from tests._owner_channel import owner_card


def _reply(**fields: str) -> str:
    return json.dumps({"decide": "ask", "reason": "needs them", "question": "Keep going?", "why": "W.", **fields})


class TestARefusedCoordinatorStartIsLoggedOnce(TestCase):
    def test_the_warning_comes_once_and_without_a_traceback_while_the_refusal_stands(self) -> None:
        row = DeferredQuestion.record(
            "Keep trying?", dedupe_marker="card:1", card=owner_card(AdminDecision.ARCHITECTURE)
        )
        settle(row, compose_row(row, one_shot=lambda _facts: _reply(manual_step="find the customer handle")))
        refused = patch(
            "teatree.loop.owner_card_hold.reach_coordinator", side_effect=TaskMintRefusedError("not a work item")
        )

        with refused, self.assertLogs("teatree.loop.owner_card_hold", level="WARNING") as logs:
            for _ in range(3):
                compose_pending(one_shot=lambda _facts: _reply())
                route_held_cards()

        warnings = [record for record in logs.records if "no coordinator" in record.getMessage()]
        assert len(warnings) == 1
        assert warnings[0].exc_info is None
