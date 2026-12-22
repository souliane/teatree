"""Composition guards for the ``Ticket`` facet chain (burndown P4 nits).

Covers two structural properties that ``test_ticket_structure.py`` (public API,
FSM graph, method count) does not.

First: the concrete ``Ticket`` does not redundantly re-list ``models.Model`` as a
direct base — every facet already derives from it via ``TicketFacet`` — while
still resolving to a concrete Django model.

Second: the former grab-bag ``TicketStatusModel`` (identity / liveness / diff
introspection AND the small direct-write status flags) is split along its own
read/write seam — read-only introspection on ``TicketIntrospectionModel``, the
direct-write status-flag mutations on ``TicketStatusModel``. Both stay abstract,
so no field moves and no migration is produced.
"""

import inspect

from django.db import models

from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_introspection import TicketIntrospectionModel
from teatree.core.models.ticket_status import TicketStatusModel


def _own_public_members(cls: type) -> set[str]:
    """Public methods/properties defined directly in *cls*'s body."""
    members: set[str] = set()
    for name, value in vars(cls).items():
        if name.startswith("_"):
            continue
        if isinstance(value, (staticmethod, classmethod, property)) or inspect.isfunction(value):
            members.add(name)
    return members


class TestNoRedundantModelBase:
    def test_models_model_is_not_a_direct_base(self) -> None:
        # The facets already carry ``models.Model`` through ``TicketFacet``;
        # re-listing it on ``Ticket`` is redundant. Dropping it must not change
        # the fact that ``Ticket`` is a concrete Django model.
        assert models.Model not in Ticket.__bases__

    def test_ticket_remains_a_concrete_django_model(self) -> None:
        assert issubclass(Ticket, models.Model)
        assert Ticket._meta.abstract is False


class TestStatusFacetCohesionSplit:
    def test_status_facet_holds_only_direct_write_flags(self) -> None:
        assert _own_public_members(TicketStatusModel) == {
            "active_wait",
            "bring_back",
            "mark_remote_missing",
            "put_on_hold",
            "reconcile_unmerged",
            "record_wait",
            "refuse_held_shipping",
            "refuse_waiting_work",
            "release_hold",
            "release_sweep_wait",
            "release_wait",
            "released_from_hold_since",
            "set_aside_from",
            "take_as_our_merge_request",
            "unignore",
            "void_merge",
            "wait_since",
            "wait_set_at",
            "wait_until",
            "withdraw_ship",
            "without_waiting_work",
            "work_wait_reason",
        }

    def test_introspection_facet_holds_the_read_only_surface(self) -> None:
        assert _own_public_members(TicketIntrospectionModel) == {
            "has_active_work",
            "last_activity_at",
            "has_checkout_source",
            "newest_task",
            "newest_task_was_cancelled",
            "newest_phase_task_was_cancelled",
            "newest_task_recorded_by_hand",
            "is_settled",
            "admits_review",
            "has_completed_phase",
            "owes_self_review_rework",
            "phase_producing_state",
            "admin_expedited",
            "ticket_number",
            "card_description",
            "card_source_url",
            "has_shippable_diff",
            "artifacts",
            "is_admissible",
            "is_conversation",
            "is_standing_conversation",
            "held_title",
            "short_description_seed",
            "owes_no_work",
            "recorded_request",
            "work_placed_elsewhere",
            "slack_answer_context",
        }

    def test_both_facets_stay_abstract_so_no_field_moves(self) -> None:
        assert TicketStatusModel._meta.abstract is True
        assert TicketIntrospectionModel._meta.abstract is True

    def test_ticket_composes_both_facets(self) -> None:
        assert issubclass(Ticket, TicketStatusModel)
        assert issubclass(Ticket, TicketIntrospectionModel)
