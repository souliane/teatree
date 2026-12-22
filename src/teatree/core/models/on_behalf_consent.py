from django.utils import timezone

from teatree.core.models.on_behalf_approval import OnBehalfApproval
from teatree.core.models.operator_identity import OperatorIdentity


def person_of(approver: str) -> str:
    spellings = [approver] if ":" in approver else [f"slack:{approver}", f"gitlab:{approver}"]
    registered = OperatorIdentity.objects.active()
    return next((key for spelled in spellings if (key := registered.person_key(spelled))), approver)


class Consent:
    @staticmethod
    def select(person: str, target: str, action: str, *, consent_id: int | None = None) -> OnBehalfApproval | None:
        rows = OnBehalfApproval.objects.for_action(target, action).order_by("created_at", "pk")
        if consent_id is not None:
            rows = rows.filter(pk=consent_id)
        key = person_of(person)
        return next((row for row in rows if person_of(row.approver_id) == key), None)

    @staticmethod
    def claim(order: OnBehalfApproval) -> bool:
        stamped = timezone.now()
        claimed = (
            OnBehalfApproval.objects.for_action(order.target, order.action)
            .filter(pk=order.pk, approver_id=order.approver_id)
            .update(consumed_at=stamped)
        )
        if claimed:
            order.consumed_at = stamped
        return bool(claimed)

    @classmethod
    def spend(cls, person: str, target: str, action: str) -> OnBehalfApproval | None:
        order = cls.select(person, target, action)
        return order if order is not None and cls.claim(order) else None

    @staticmethod
    def give_back(order: OnBehalfApproval) -> None:
        if OnBehalfApproval.objects.filter(pk=order.pk, consumed_at=order.consumed_at).update(consumed_at=None):
            order.consumed_at = None
