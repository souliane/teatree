"""Which repository a CLEAR records its verdict under, and which one it scopes the merge to."""

from typing import TYPE_CHECKING

from teatree.core.gates.e2e_repo_scope import has_mandatory_e2e_scope
from teatree.core.merge import (
    MergePreconditionError,
    known_repo_slugs,
    normalize_repo_slug,
    reconcile_issuance_slug,
    slug_is_registered_repo,
)
from teatree.core.models import PullRequest
from teatree.core.overlay_loader import get_overlay
from teatree.utils.overlay_pin import pinned_overlay_name

if TYPE_CHECKING:
    from teatree.core.models import ClearRequest


def verdict_slug_of(request: "ClearRequest", resolved_slug: str, *, require_head_match: bool = False) -> str:
    """The repo the MERGE will bind to, so the by-product verdict is keyed where the gate reads it.

    ``resolve_pr_repo_slug`` is only half of what the keystone does: it then runs
    ``_reconcile_slug_against_reviewed_sha``, which recovers the real repo when the
    initial slug's PR does not carry the reviewed SHA. Issuance skipping that half is
    the trap in its most durable form — a CLEAR for a downstream overlay's PR
    records its verdict under the running clone's ``origin``, the merge queries the
    recovered repo, finds nothing, and the CLEAR is unmergeable for its whole life
    with re-issuing reproducing the same wrong slug.

    The reconcile is skipped for a slug the registry NAMES as a repo, which
    ``resolve_pr_repo_slug`` returns unchanged and which no fallback could have
    mis-resolved — so an ordinary CLEAR pays no forge read. Shape alone is not
    enough evidence: ``_looks_like_owner_repo`` reads a head branch such as
    ``review-fixes/docs`` as ``owner/repo``, and skipping on that keyed the verdict
    into a namespace no repo-scoped gate ever reads. The shape test stands when
    the registry is empty and the overlay declares no repository scope. A reconcile
    that refuses keeps the initial slug only when the overlay declares no repository
    scope. A scoped gate needs the alias bound to the reviewed head before it can
    use a repo exemption or select the owning ticket.
    """
    if normalize_repo_slug(request.slug) and (
        slug_is_registered_repo(request.slug) or (not require_head_match and not known_repo_slugs())
    ):
        return resolved_slug
    return reconcile_issuance_slug(
        initial_slug=resolved_slug,
        pr_id=request.pr_id,
        reviewed_sha=request.reviewed_sha.strip().lower(),
        host_kind=request.host_kind,
        require_head_match=require_head_match,
    )


def clear_repository_slugs(request: "ClearRequest", initial_slug: str) -> tuple[str, str]:
    """Return the repositories for the recorded verdict and the E2E preflight."""
    scoped = _clear_uses_repo_scope(request)
    if scoped or request.ticket is not None or slug_is_registered_repo(request.slug):
        verdict_slug = verdict_slug_of(request, initial_slug, require_head_match=scoped)
        return verdict_slug, verdict_slug
    if normalize_repo_slug(request.slug) and not known_repo_slugs():
        scoped = _legacy_owner_may_be_scoped(request)
        verdict_slug = verdict_slug_of(request, initial_slug, require_head_match=scoped)
        return verdict_slug, verdict_slug

    try:
        verdict_slug = verdict_slug_of(request, initial_slug, require_head_match=True)
    except MergePreconditionError:
        if _legacy_owner_may_be_scoped(request):
            raise
        return initial_slug, request.slug

    return verdict_slug, verdict_slug


def _legacy_owner_may_be_scoped(request: "ClearRequest") -> bool:
    overlays = PullRequest.objects.legacy_owning_overlays(pr_id=request.pr_id, host_kind=request.host_kind)
    return any(name and _has_repo_scope(name) for name in overlays)


def _clear_uses_repo_scope(request: "ClearRequest") -> bool:
    """Whether this CLEAR could treat an unknown alias as outside a repository allowlist."""
    if request.ticket is not None:
        return _has_repo_scope(request.ticket.overlay)
    if (pinned := pinned_overlay_name()) and _has_repo_scope(pinned):
        return True
    if slug_is_registered_repo(request.slug):
        return False
    # An unqualified merge number is meaningful only to the owners of its candidate repos.
    candidates = PullRequest.objects.filter(iid=str(request.pr_id)).values_list("ticket__overlay", flat=True).distinct()
    return any(name and _has_repo_scope(name) for name in candidates)


def _has_repo_scope(overlay_name: str) -> bool:
    overlay = get_overlay(overlay_name or None)
    return has_mandatory_e2e_scope(overlay)
