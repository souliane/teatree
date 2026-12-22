"""The standing substrate-merge authorization — ONE policy for both merge paths.

A substrate change is held for the owner by default. The owner's recorded standing order
(an :class:`~teatree.core.models.owner_grant.OwnerGrant` naming ``SUBSTRATE_AUTO_MERGE_GATE`` for the overlay) lifts
that hold, and both the keystone/CLEAR path (:mod:`teatree.core.merge.authorization`) and the solo-overlay
``pr_sweep`` bypass (:mod:`teatree.loop.scanners.pr_sweep_substrate`) resolve it here, so the two can never disagree
about the same PR.

The hold is a blast-radius sign-off, never a quality gate: lifting it changes only WHO authorizes the substrate
merge. The floor below it — an independent cold-review verdict bound to the live head, reviewed-SHA bind, CI-green,
not-draft, maker≠checker, anti-vacuity — runs unchanged on both paths.
"""

from dataclasses import dataclass

from teatree.core.models.owner_grant import OwnerGrant
from teatree.hooks.gate_escape import SUBSTRATE_AUTO_MERGE_GATE


@dataclass(frozen=True, slots=True)
class SubstrateStandingAuthorization:
    """The owner id a standing substrate-merge grant authorizes, stamped onto the consumed CLEAR and its audit row."""

    delegated_by: str = ""

    def __bool__(self) -> bool:
        return bool(self.delegated_by)


def substrate_standing_authorization(
    *, overlay_name: str, presented_authorizer: str = ""
) -> SubstrateStandingAuthorization:
    """The ONE substrate-authorization policy decision, shared by both merge paths.

    An explicitly presented authorizer must still equal the owner the standing grant records; deleting the grant
    revokes the order on the next attempt.
    """
    name = overlay_name.strip()
    grant = OwnerGrant.objects.naming(SUBSTRATE_AUTO_MERGE_GATE, name) if name else None
    if grant is None:
        return SubstrateStandingAuthorization()
    owner = grant.recorded_by.strip()
    presented = presented_authorizer.strip()
    return SubstrateStandingAuthorization(delegated_by=owner if not presented or presented == owner else "")


def configured_substrate_grant(*, overlay_name: str) -> SubstrateStandingAuthorization:
    """The standing grant as configured, requiring no per-merge presentation."""
    return substrate_standing_authorization(overlay_name=overlay_name)


def resolve_overlay_by_repo_identity(*slugs: str, fallback: str = "") -> str:
    """The overlay owning the first *slugs* entry that resolves, else *fallback*.

    Repo identity (:func:`infer_overlay_for_url` over every overlay's
    ``get_workspace_repos``) is authoritative; *fallback* is the stored overlay
    token, used only when no slug resolves — see :func:`_resolve_clear_overlay_name`
    for why the token is the last resort.
    """
    from teatree.core.overlay_loader import infer_overlay_for_url

    for slug in slugs:
        inferred = infer_overlay_for_url(slug.strip()).strip()
        if inferred:
            return inferred
    return fallback.strip()
