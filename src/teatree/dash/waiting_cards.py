"""The owner cards that wait for one signed-in person, as the inbox lists them and the top bar counts them."""

from typing import NamedTuple

from teatree.core.answering.card_authority import answerable_cards, asks_a_person
from teatree.core.models import DeferredQuestion, OperatorIdentity
from teatree.core.models.question_withheld import withheld_card
from teatree.core.operator_auth.dashboard_roles import DashRole, dashboard_role_of
from teatree.core.question_heal import CardWording


class WaitingCards(NamedTuple):
    """The cards one person may answer, and those whose text is kept back because it holds a credential's value."""

    answerable: list[DeferredQuestion]
    kept_back: list[DeferredQuestion]


def cards_waiting_for(user: object) -> WaitingCards:
    """The cards that wait for *user*, oldest first; none for a visitor or a sign-in that names no person."""
    waiting = WaitingCards([], [])
    pk = getattr(user, "pk", None)
    person = OperatorIdentity.objects.person_of_user(pk) if pk else ""
    if not person:
        return waiting
    for row in answerable_cards(person, admin=dashboard_role_of(user) is DashRole.ADMIN):
        asked = asks_a_person(row)
        if not CardWording.secret_in(row):
            waiting.answerable.extend([row] if asked else [])
        elif asked or withheld_card(row):
            waiting.kept_back.append(row)
    return waiting
