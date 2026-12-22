"""What kind of card a row is: its marker prefix names it, else its decision does, else it is no card at all."""

import pytest

from teatree.core.modelkit.owner_decision import (
    ADMIN_KEPT_DECISIONS,
    ADMIN_RAISABLE_DECISIONS,
    ALLOWED_CARD_KINDS,
    AdminDecision,
)
from teatree.types import AdminCardKind, card_kind, card_marker

#: A marker that opens with no kind of the table, so only the decision can name the card.
NO_KIND_MARKER = "producer-ask:5"


@pytest.mark.parametrize("kind", list(AdminCardKind))
def test_a_marker_that_opens_with_a_kind_is_that_kind(kind: AdminCardKind) -> None:
    assert card_kind(f"{kind.value}7", None) is kind


def test_a_marker_wins_over_the_decision_a_start_card_carries() -> None:
    assert card_kind(f"{AdminCardKind.START.value}12", AdminDecision.PRODUCT_SCOPE) is AdminCardKind.START


@pytest.mark.parametrize("decision", list(AdminDecision))
def test_every_decision_is_its_own_kind_whatever_its_marker(decision: AdminDecision) -> None:
    """Every decision an admin may be asked about reaches one, as on main, until the admins choose otherwise."""
    kind = AdminCardKind(card_marker(decision))
    assert card_kind(NO_KIND_MARKER, decision) is kind
    assert card_kind(card_marker(decision, "abc"), decision) is kind


def test_the_raisable_decisions_are_the_decisions_the_table_lists() -> None:
    assert {card_kind(NO_KIND_MARKER, decision) for decision in ADMIN_RAISABLE_DECISIONS} <= ALLOWED_CARD_KINDS
    assert set(ADMIN_RAISABLE_DECISIONS) == {
        decision for decision in AdminDecision if card_kind(NO_KIND_MARKER, decision) is not None
    }


def test_a_row_with_no_decision_and_no_kind_marker_is_no_card() -> None:
    assert card_kind(NO_KIND_MARKER, None) is None


def test_the_kept_decisions_are_the_decisions_the_table_lists() -> None:
    assert {AdminCardKind(f"{decision}:") for decision in ADMIN_KEPT_DECISIONS} <= ALLOWED_CARD_KINDS
    assert {decision.value for decision in ADMIN_KEPT_DECISIONS} == {
        "credentials",
        "money_or_plan",
        "public_post",
        "irreversible",
    }


def test_the_sample_marker_opens_with_no_kind_of_the_table() -> None:
    assert not any(NO_KIND_MARKER.startswith(kind) for kind in AdminCardKind)
