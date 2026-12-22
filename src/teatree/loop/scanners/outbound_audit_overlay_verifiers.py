"""Overlay-bound verifier factories for the outbound-audit scanner.

The outbound-audit scanner (``loop.scanners.outbound_audit``) routes each
claim through a verifier built with the SAME overlay's credentials that
posted it. This module owns the per-overlay factories so the scanner
file stays under the module-health LOC cap.

It reads ``claim.extra["overlay"]`` and binds each verifier to that overlay's own
credential pipeline: a repo readable only by a non-default token answers 404 to any
other, which would read as drift.

The single-overlay factories in :mod:`outbound_audit` delegate here with
``overlay_name=""`` for callers that record no overlay context.
"""

from http import HTTPStatus
from typing import TYPE_CHECKING

import httpx

from teatree import forge_credentials
from teatree.backends.gitlab.overlay_api import overlay_gitlab_base_url

if TYPE_CHECKING:
    from teatree.backends.gitlab.api import GitLabAPI
    from teatree.core.models import OutboundClaim as OutboundClaimModel
    from teatree.loop.scanners.outbound_audit import Verifier


def slack_dm_verifier_for_overlay(overlay_name: str) -> "Verifier | None":
    """Build a Slack-DM verifier bound to a specific overlay's messaging backend.

    ``overlay_name`` is the value recorded on ``OutboundClaim.extra["overlay"]``
    at post time. Empty string is the canonical single-overlay default
    (the same key ``messaging_from_overlay`` uses when no overlay is
    explicitly selected).

    Mirrors the legacy verifier's error doctrine:

    - An empty permalink (the backend's "ok=false" / 404-equivalent
        return shape: ``channel_not_found`` / ``message_not_found``)
        → :class:`VerifyResult.drift` — the message did not land.
    - Any transport-level exception (``httpx.HTTPStatusError`` for HTTP
        5xx, ``httpx.NetworkError`` for connection failures, etc.)
        → re-raise. ``scan()`` catches and skips the row silently so we
        do not spam drift DMs on a temporary backend outage.

    Returns ``None`` (no verifier) when the overlay's messaging backend
    can't be constructed — the scanner emits ``outbound.audit_skipped``
    rather than treating that as drift.
    """
    from teatree.loop.scanners.outbound_audit import VerifyResult

    try:
        from teatree.core.backend_factory import messaging_from_overlay
    except Exception:  # noqa: BLE001 — backend construction is best-effort; degrade to no verifier
        return None
    backend = messaging_from_overlay(overlay_name=overlay_name or None)
    if backend is None:
        return None

    def _verify(claim: "OutboundClaimModel") -> "VerifyResult":
        channel = str(claim.extra.get("channel", ""))
        ts = str(claim.extra.get("ts", ""))
        if not (channel and ts):
            return VerifyResult.ok()
        # Let httpx.* and any other transport-layer exception propagate
        # so ``scan()`` can skip the row silently — drift is reserved for
        # "the backend told us the artifact is gone", not "we could not
        # reach the backend".
        permalink = backend.get_permalink(channel=channel, ts=ts)
        if not permalink:
            return VerifyResult.drift(f"Slack message {ts} not found in {channel}")
        return VerifyResult.ok()

    return _verify


def gitlab_api_for_overlay(overlay_name: str) -> "GitLabAPI | None":
    """Build a ``GitLabAPI`` instance using the named overlay's credentials.

    Returns ``None`` when the overlay can't be resolved, its GitLab token
    doesn't resolve, or the ``GitLabAPI`` module isn't importable.
    Mirrors the legacy ``GitLabAPI()`` constructor's resolve-or-skip
    contract, but reads the token from the matching overlay rather than
    the process-global env/pass fallback.
    """
    try:
        from teatree.backends.gitlab.api import GitLabAPI
    except Exception:  # noqa: BLE001 — a GitLabAPI import failure degrades to no verifier
        return None
    resolution = forge_credentials.resolve_named_overlay_token(overlay_name, credential="gitlab_token")
    if resolution.state is not forge_credentials.ForgeTokenState.TOKEN:
        return None
    base_url = overlay_gitlab_base_url(overlay_name)
    try:
        client = GitLabAPI(token=resolution.token, base_url=base_url)
    except Exception:  # noqa: BLE001 — a failed GitLabAPI construction yields no verifier
        return None
    # Resolve-or-skip: a client with no resolved token would raise
    # BackendResolutionError on first use (the fail-loud transport boundary), so
    # skip verification cleanly rather than hand back a client that cannot call.
    return client if getattr(client, "token", "") else None


def gitlab_note_verifier_for_overlay(overlay_name: str) -> "Verifier | None":
    """Build a GitLab-note verifier from the named overlay's GitLab token."""
    from teatree.loop.scanners.outbound_audit import VerifyResult, _gitlab_api_for_overlay

    api = _gitlab_api_for_overlay(overlay_name)
    if api is None:
        return None

    def _verify(claim: "OutboundClaimModel") -> "VerifyResult":
        repo = str(claim.extra.get("repo", ""))
        mr = claim.extra.get("mr")
        artifact_id = str(claim.extra.get("artifact_id", ""))
        endpoint = str(claim.extra.get("endpoint", "notes"))
        if not (repo and isinstance(mr, int) and artifact_id):
            return VerifyResult.ok()
        encoded = repo.replace("/", "%2F")
        sub = "draft_notes" if "draft_notes" in endpoint else "notes"
        if not artifact_id.isdigit():
            return VerifyResult.ok()
        try:
            api.get_json(f"projects/{encoded}/merge_requests/{mr}/{sub}/{artifact_id}")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == HTTPStatus.NOT_FOUND:
                return VerifyResult.drift(f"GitLab note {artifact_id} not found on !{mr}")
            raise
        return VerifyResult.ok()

    return _verify


def gitlab_approve_verifier_for_overlay(overlay_name: str) -> "Verifier | None":
    """Build a GitLab-approve verifier from the named overlay's credentials."""
    from teatree.loop.scanners.outbound_audit import VerifyResult, _gitlab_api_for_overlay, _usernames_from_approvers

    api = _gitlab_api_for_overlay(overlay_name)
    if api is None:
        return None
    try:
        my_username = api.current_username()
    except Exception:  # noqa: BLE001 — an unreachable API degrades to no verifier
        return None
    if not my_username:
        return None

    def _verify(claim: "OutboundClaimModel") -> "VerifyResult":
        repo = str(claim.extra.get("repo", ""))
        mr = claim.extra.get("mr")
        endpoint = str(claim.extra.get("endpoint", "approve"))
        if not (repo and isinstance(mr, int)):
            return VerifyResult.ok()
        encoded = repo.replace("/", "%2F")
        try:
            approvals = api.get_json(f"projects/{encoded}/merge_requests/{mr}/approvals")
        except httpx.HTTPStatusError as exc:
            if exc.response.status_code == HTTPStatus.NOT_FOUND:
                return VerifyResult.drift(f"GitLab MR !{mr} approvals endpoint 404")
            raise
        raw_approved = approvals.get("approved_by") if isinstance(approvals, dict) else None
        approved_by: list[object] = list(raw_approved) if isinstance(raw_approved, list) else []
        names = _usernames_from_approvers(approved_by)
        present = my_username in names
        if endpoint == "approve" and not present:
            return VerifyResult.drift(
                f"Approval by {my_username} not present on !{mr} (claimed approve)",
            )
        if endpoint == "unapprove" and present:
            return VerifyResult.drift(
                f"Approval by {my_username} still present on !{mr} (claimed unapprove)",
            )
        return VerifyResult.ok()

    return _verify


__all__ = [
    "gitlab_api_for_overlay",
    "gitlab_approve_verifier_for_overlay",
    "gitlab_note_verifier_for_overlay",
    "slack_dm_verifier_for_overlay",
]
