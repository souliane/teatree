"""The owner's standing order to auto-merge substrate on one overlay, recorded as the owner's grant."""

from teatree.core.models import OwnerGrant
from teatree.core.models.owner_grant import GrantScope, GrantWitness
from teatree.hooks.gate_escape import SUBSTRATE_AUTO_MERGE_GATE


def record_substrate_auto_merge_grant(overlay: str, owner: str) -> OwnerGrant:
    return OwnerGrant.objects.record(
        quote=f"{owner} lets substrate auto-merge",
        source="a session note",
        recorded_by=owner,
        scope=GrantScope(gates=(SUBSTRATE_AUTO_MERGE_GATE,), subject=overlay),
        witness=GrantWitness(quote_found=True),
    )
