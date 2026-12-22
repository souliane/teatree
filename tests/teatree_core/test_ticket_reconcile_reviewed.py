"""``Ticket.reconcile_reviewed`` — gate-driven FSM catch-up.

The shipping gate verifies the required phases on ``Session.visited_phases``
(the single source of truth) and then advances the FSM to SELF_REVIEWED so
``ship()`` is legal. This transition is the FSM-level expression of that
reconciliation: any pre-SELF_REVIEWED state -> SELF_REVIEWED, no task conditions
(the gate already attested the work via the session record).
"""

import pytest
from django.test import TestCase
from django_fsm import TransitionNotAllowed

from teatree.core.models import Ticket

_REFUSED_STATES = frozenset(
    {
        Ticket.State.PR_OPENED,
        Ticket.State.MERGED,
        Ticket.State.DELIVERED,
        Ticket.State.REVIEW_DELIVERED,
        Ticket.State.IGNORED,
        Ticket.State.ON_HOLD,
    }
)


class TestReconcileReviewed(TestCase):
    def test_started_reconciles_to_reviewed(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.WORK_STARTED)
        ticket.reconcile_reviewed()
        ticket.save()
        assert ticket.state == Ticket.State.SELF_REVIEWED

    def test_not_started_reconciles_to_reviewed(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.NOT_STARTED)
        ticket.reconcile_reviewed()
        ticket.save()
        assert ticket.state == Ticket.State.SELF_REVIEWED

    def test_reviewed_is_idempotent(self) -> None:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.SELF_REVIEWED)
        ticket.reconcile_reviewed()
        ticket.save()
        assert ticket.state == Ticket.State.SELF_REVIEWED

    def test_reviewed_reconcile_preserves_shipping_hold(self) -> None:
        hold = {"reason": "no worktree row", "skipped": "no shippable diff"}
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.SELF_REVIEWED, extra={"shipping_hold": hold})
        ticket.reconcile_reviewed()
        ticket.save()
        ticket.refresh_from_db()
        assert ticket.extra["shipping_hold"] == hold

    def test_reconcile_from_started_clears_stale_shipping_hold(self) -> None:
        ticket = Ticket.objects.create(
            overlay="test", state=Ticket.State.WORK_STARTED, extra={"shipping_hold": {"reason": "stale"}}
        )
        ticket.reconcile_reviewed()
        ticket.save()
        ticket.refresh_from_db()
        assert "shipping_hold" not in ticket.extra

    def test_in_review_reconciles_to_reviewed(self) -> None:
        """REVIEW_REQUESTED reconciles back to REVIEWED so a stranded ticket can re-ship.

        A failed/incomplete prior ship leaves the ticket at REVIEW_REQUESTED with
        no PR; reconciling it lets the gate-passing ticket re-ship. PR_OPENED
        stays terminal (genuine post-ship success).
        """
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.REVIEW_REQUESTED)
        ticket.reconcile_reviewed()
        ticket.save()
        assert ticket.state == Ticket.State.SELF_REVIEWED

    def test_retrospected_reconciles_to_reviewed(self) -> None:
        """RETRO_RECORDED is non-terminal and must reconcile to REVIEWED.

        The enumerated source list omitted RETRO_RECORDED, so a
        re-provisioned ticket whose FSM lingered there denied ``pr create``
        with ``{'allowed': False, 'missing': []}`` even though its phase
        ledger satisfied the gate. Phase-driven reconcile: any non-terminal
        state reconciles.
        """
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.RETRO_RECORDED)
        ticket.reconcile_reviewed()
        ticket.save()
        assert ticket.state == Ticket.State.SELF_REVIEWED

    def test_every_allowed_state_reconciles_to_reviewed(self) -> None:
        for state in set(Ticket.State) - _REFUSED_STATES:
            ticket = Ticket.objects.create(overlay="test", state=state)
            ticket.reconcile_reviewed()
            ticket.save()
            assert ticket.state == Ticket.State.SELF_REVIEWED, f"{state} did not reconcile"

    def test_reconcile_preserves_settled_and_held_tickets(self) -> None:
        for state in _REFUSED_STATES:
            ticket = Ticket.objects.create(overlay="test", state=state)
            with pytest.raises(TransitionNotAllowed):
                ticket.reconcile_reviewed()

    def test_source_set_is_complete_partition_of_all_states(self) -> None:
        """The reconcile-source and refusal sets account for all states.

        The reconcile source is an explicit list (class-body comprehensions
        can't see ``State``). This asserts the partition is exhaustive so a
        FUTURE added State member is caught HERE (at the list) instead of
        silently re-introducing the enumerated-source `{'allowed': False,
        'missing': []}` recurrence.
        """
        all_states = set(Ticket.State)
        source = set(Ticket._RECONCILE_SOURCE_STATES)
        assert _REFUSED_STATES - {Ticket.State.ON_HOLD} == Ticket.settled_states()
        assert source.isdisjoint(_REFUSED_STATES), "a state is both reconcilable and refused"
        assert source | _REFUSED_STATES == all_states, (
            f"State partition incomplete — unclassified: {all_states - source - _REFUSED_STATES}"
        )
