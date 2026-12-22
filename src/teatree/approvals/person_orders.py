"""Whose live order may have the factory act in that person's own name: only the verified person running the act."""

from teatree.core.answering.on_behalf_order import consents
from teatree.core.models import OnBehalfApproval
from teatree.core.models.on_behalf_approval import canonical_on_behalf_target
from teatree.core.models.on_behalf_consent import Consent, person_of
from teatree.core.models.operator_identity import OperatorIdentity, current_identity
from teatree.forge_writer.owner_request import gitlab_person


class OrderMissingError(PermissionError):
    pass


def _verified(identity: str) -> str:
    """The person key of a registered identity; ``""`` for one no registered person holds."""
    return OperatorIdentity.objects.active().person_key(identity) if identity else ""


def ordering_people(target: str, action: str) -> tuple[str, ...]:
    acting = _verified(current_identity())
    approvers = consents(target, action).values_list("approver_id", flat=True)
    return (acting,) if acting and any(person_of(approver) == acting for approver in approvers) else ()


def spend(person: str, target: str, action: str, *, selected: OnBehalfApproval | None = None) -> OnBehalfApproval:
    """Spend the oldest live order of *person*, who must be the verified person running the act."""
    key = _verified(gitlab_person(person))
    if key and key == _verified(current_identity()):
        order = Consent.select(key, target, action, consent_id=selected.pk if selected is not None else None)
        if order is not None and Consent.claim(order):
            return order
    msg = f"{person} gave no live order to {action} on {canonical_on_behalf_target(target)} that may act in their name"
    raise OrderMissingError(msg)
