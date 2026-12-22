"""Unknown-repo SCOPE gate — opt-in, fail-CLOSED on a clean "unknown" verdict.

A push or merge to a repo whose ``(forge-host, namespace)`` falls within NO
overlay-declared scope (``owned_repos``) is the one action the agent should
pause on: it may be a mis-targeted remote or a repo the operator never meant
the agent to touch. This gate holds such an action for the operator.

Polarity (the load-bearing distinction):

*   A clean **"unknown" VERDICT** (the repo is identifiable but outside scope)
    fails **CLOSED** — block/ask. This is the OPPOSITE of the VISIBILITY gate
    (``teatree.hooks.publish_destination``), which fails OPEN: an unknown
    repo there is treated as not-private. Ownership-unknown → ask; visibility-
    unknown → scan-as-public. Never reuse the visibility verdict.
*   A gate **internal EXCEPTION** (a resolver bug, an unimportable dependency)
    is a separate concern handled by the *caller* / hook wrapper, which fails
    OPEN (never-lockout) — a gate bug must never brick every push.

Opt-in + misconfig guard:

*   ``require_owned_repo_approval`` False (default) → pass. Unmodified overlays
    never see this gate.
*   ``owned_repos`` empty under the flag → pass (misconfig guard: a flag set
    with no declared scope must not block EVERYTHING).
*   ``approved`` (the caller's per-invocation human authorization; the merge
    command accepts ``--human-authorized <id>``) → pass. It is never persisted.
*   verdict ``unknown`` → raise :class:`UnownedRepoError` (block-with-remediation).
"""

import logging
from enum import StrEnum
from typing import TYPE_CHECKING, Protocol, TypedDict

from teatree.core.intake.repo_scope import host_aware_owns, identity_from_host_and_slug
from teatree.utils.throttled_log import warn_throttled

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase


class MergeKeystoneResult(TypedDict, total=False):
    """The §17.4 keystone-merge result (success, escalation, or precondition refusal)."""

    merged: bool
    pr_id: int
    slug: str
    merged_sha: str
    ticket_id: int
    ticket_state: str
    error: str
    escalated: bool
    # ``"awaiting_critic"`` is a live-critic wait; ``"substrate"`` is an escalated
    # substrate hold; empty/absent is every other refusal.
    escalation_kind: str
    # The standing substrate authorizer id when the merge was
    # authorized by the owner's standing substrate auto-merge grant;
    # absent for every other merge, so the loop edge posts the "informed, not asked"
    # Slack notification only when present.
    standing_delegation_by: str


class _MergeClearLike(Protocol):
    """The read surface ``merge_clear_refusal`` needs off a CLEAR row.

    Members are read-only properties, not mutable attributes: every consumer only
    READS them, and a bare attribute excludes the Django model that is the sole real
    implementation — a model field is a class-level descriptor (``CharField[str]``,
    not ``str``), which cannot satisfy a settable protocol member.
    """

    @property
    def slug(self) -> str: ...

    @property
    def pr_id(self) -> int | str: ...

    @property
    def ticket(self) -> object: ...

    def is_substrate(self) -> bool: ...  # pragma: no branch


class PushScopeVerdict(StrEnum):
    ALLOW = "allow"
    REQUIRE_APPROVAL = "require_approval"


def _opted_in_scopes(overlays: dict[str, "OverlayBase"]) -> list[dict[str, list[str]]]:
    return [
        overlay.config.owned_repos
        for overlay in overlays.values()
        if overlay.config.require_owned_repo_approval and overlay.config.owned_repos
    ]


def classify_active_push(remote: str) -> PushScopeVerdict:
    """Classify a push to *remote* (``host/owner/repo``) against the live registered overlays.

    Thin wrapper for the push hook. Any discovery error fails OPEN
    (:attr:`PushScopeVerdict.ALLOW`) — a broken overlay must never wedge a push
    (never-lockout on the internal-exception axis, distinct from the clean
    unknown verdict above which fails closed).
    """
    from teatree.core.overlay_loader import get_all_overlays

    try:
        overlays = get_all_overlays()
    except Exception:  # noqa: BLE001 — broken overlay must not wedge a push; fail OPEN.
        warn_throttled(
            logger,
            "owned_repo_guard:classify_active_push",
            "owned-repo scope gate: overlay resolution failed while classifying a push — failing OPEN "
            "(the scope gate is disabled until the overlay registry loads); fix the overlay so pushes are scoped",
            exc_info=True,
        )
        return PushScopeVerdict.ALLOW
    host, _, slug = remote.partition("/")
    return scope_verdict(host, slug, overlays)


def scope_verdict(host: str, slug: str, overlays: dict[str, "OverlayBase"]) -> PushScopeVerdict:
    """Classify a push or merge target ``(host, slug)`` against every overlay's scope.

    REQUIRE_APPROVAL only when some overlay opted in AND the target is
    identifiably out-of-scope (host known, namespace owned by no opted-in
    overlay). ALLOW otherwise.

    An UNRESOLVABLE host (a merge with no issue/PR URL to recover it from) is the
    *uncertainty* axis, NOT a clean unknown verdict — the target cannot be
    classified, so it fails OPEN (never-lockout).
    """
    scopes = _opted_in_scopes(overlays)
    if not scopes:
        return PushScopeVerdict.ALLOW
    identity = identity_from_host_and_slug(host, slug)
    if not identity.host:
        return PushScopeVerdict.ALLOW
    if any(host_aware_owns(owned, identity) for owned in scopes):
        return PushScopeVerdict.ALLOW
    return PushScopeVerdict.REQUIRE_APPROVAL


def escalated_merge_result(clear: "_MergeClearLike", error: str) -> MergeKeystoneResult:
    """The canonical "merge held, re-escalate" result for a CLEAR.

    Shared by every keystone-merge refusal (scope-gate AND merge-precondition)
    so the held-merge result shape stays defined in exactly one place. Carries
    ``escalation_kind = "substrate"`` when the held CLEAR is substrate, so the
    loop edge pings the owner ONCE and holds (ping-and-hold) — and only on
    substrate, never on every held merge.
    """
    return {
        "merged": False,
        "escalated": True,
        "pr_id": int(clear.pr_id),
        "slug": clear.slug,
        "error": error,
        "escalation_kind": "substrate" if clear.is_substrate() else "",
    }


def merge_clear_refusal(clear: "_MergeClearLike", *, approved: bool) -> MergeKeystoneResult | None:
    """Escalation result when a keystone merge targets a repo outside every overlay's scope.

    The keystone-merge chokepoint counterpart of the push gate: a CLEAR whose
    ``(host, slug)`` no opted-in overlay owns is held for the operator —
    returning a ready-made escalation result (``merged`` False, ``escalated``
    True, the actionable ``error``), FSM untouched — unless a per-invocation
    human authorization is re-presented. The host is recovered from the
    ticket's ``issue_url`` (the keystone slug is host-less). Returns ``None``
    (proceed) when *approved*, in scope, or no overlay opted in; a resolution
    EXCEPTION also returns ``None`` (fail OPEN — never-lockout).
    """
    if approved:
        return None
    try:
        from teatree.core.overlay_loader import get_all_overlays

        issue_url = str(getattr(clear.ticket, "issue_url", "") or "")
        verdict = scope_verdict(issue_url, clear.slug, get_all_overlays())
    except Exception:  # noqa: BLE001 — a resolver error must never wedge a merge; fail OPEN.
        warn_throttled(
            logger,
            "owned_repo_guard:merge_clear_refusal",
            "owned-repo scope gate: overlay resolution failed while classifying a keystone merge target — "
            "failing OPEN (the scope gate is disabled until the overlay registry loads); the merge's other "
            "gates (cold-review, SHA-bind, substrate) remain in force",
            exc_info=True,
        )
        return None
    if verdict is not PushScopeVerdict.REQUIRE_APPROVAL:
        return None
    return escalated_merge_result(
        clear,
        f"merge target `{clear.slug}` (#{clear.pr_id}) is OUTSIDE every overlay's declared "
        "working scope (`owned_repos`). The keystone holds an out-of-scope merge for the "
        "operator: add its host/namespace to `[overlays.<name>.owned_repos]`, or re-present "
        "the human authorization (`--human-authorized <id>`).",
    )
