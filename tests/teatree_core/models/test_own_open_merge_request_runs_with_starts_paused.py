"""With ticket starts paused, our own open merge request is still followed up and shipped.

The shipped maintenance preset is in force (no intake, no new ticket) and no ticket holds an admin's start approval;
the start gate, the persistence of the loop's dispatches and the posture decisions are the real ones.
"""

import pytest
from django.test import TestCase

from teatree.colleague_review.first_review_request import REVIEW_REQUEST_ACTION
from teatree.core.colleague_actions import OWN_MR_MERGE
from teatree.core.mode_resolution import colleague_action_allowed
from teatree.core.models import Mode, ModeOverride, Task, Ticket
from teatree.core.models.ticket_start_record import refuse_start_forever, start_approval
from teatree.loop.dispatch import DispatchAction
from teatree.loop.dispatch_tables import AGENT_BY_KIND
from teatree.loops.preset_seed import default_preset_specs
from tests._own_merge_request_scope import owners_merge_requests_in_scope
from tests.teatree_core.models.test_ticket_start_record import ADMIN, MR, _debug, _persist

pytestmark = pytest.mark.real_start_gate

_PAUSED = "maintenance"


def _starts_paused() -> None:
    [spec] = [spec for spec in default_preset_specs() if spec.name == _PAUSED]
    Mode.objects.update_or_create(
        name=spec.name, defaults={"entries": dict(spec.entries), "allowed_actions": list(spec.allowed_actions)}
    )
    ModeOverride.objects.set_override(spec.name, reason="no new ticket starts until the switch")


def _review_of_its_head() -> DispatchAction:
    payload = {"pr_url": MR, "url": MR, "slug": "team/repo", "pr_id": 9, "head_sha": "b" * 40, "self_pr": True}
    return DispatchAction(kind="agent", zone=AGENT_BY_KIND["self_pr_review.dispatch"], detail="review", payload=payload)


class TestOurOpenMergeRequestRunsWithStartsPaused(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.enterContext(owners_merge_requests_in_scope("team/repo"))
        _starts_paused()

    def test_starts_are_paused_while_our_merge_request_gets_its_fix_round_with_no_start_card(self) -> None:
        assert Mode.objects.get(name=_PAUSED).entries["tickets"] is False

        [fix] = _persist(_debug())

        ticket = Ticket.objects.get(issue_url=MR)
        assert fix.ticket_id == ticket.pk
        assert start_approval(ticket) is None

    def test_its_head_is_reviewed_with_no_start_card(self) -> None:
        [review] = _persist(_review_of_its_head())

        assert review.phase == "reviewing"
        assert start_approval(review.ticket) is None

    def test_its_review_request_and_its_merge_are_let_out(self) -> None:
        assert colleague_action_allowed(REVIEW_REQUEST_ACTION, when_unreadable=False)
        assert colleague_action_allowed(OWN_MR_MERGE, when_unreadable=False)

    def test_an_admins_never_on_its_ticket_still_holds_it(self) -> None:
        _persist(_debug())
        refuse_start_forever(Ticket.objects.get(issue_url=MR), by=ADMIN)
        Task.objects.all().delete()

        assert _persist(_debug()) == []
