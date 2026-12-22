"""The owner cards that wait for one signed-in person, as the inbox lists them and the top bar counts them."""

from teatree.core.answering.card_authority import answerable_cards, asks_a_person
from teatree.core.models import DeferredQuestion, OperatorIdentity
from teatree.core.operator_auth.dashboard_roles import DashRole, dashboard_role_of


def cards_waiting_for(user: object) -> list[DeferredQuestion]:
    """The cards *user* may answer, oldest first; none for a visitor or a sign-in that names no person."""
    pk = getattr(user, "pk", None)
    person = OperatorIdentity.objects.person_of_user(pk) if pk else ""
    if not person:
        return []
    admin = dashboard_role_of(user) is DashRole.ADMIN
    return [row for row in answerable_cards(person, admin=admin) if asks_a_person(row)]
