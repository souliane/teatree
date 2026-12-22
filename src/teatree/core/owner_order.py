"""The owner's recorded order to approve or merge exactly one merge request: the one place it is read."""

from teatree.core.models.owner_grant import OwnerGrant
from teatree.core.owner_grant_subjects import names_a_forge_item
from teatree.hooks.gate_escape import PRODUCT_APPROVAL_GATE


def owner_order(url: str) -> OwnerGrant | None:
    """The owner's recorded order to approve or merge exactly this merge request; one naming its ticket does not."""
    return OwnerGrant.objects.naming(PRODUCT_APPROVAL_GATE, url) if names_a_forge_item(url) else None
