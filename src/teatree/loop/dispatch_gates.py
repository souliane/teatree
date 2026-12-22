"""Network/DB seams for the loop dispatcher.

Unlike :mod:`teatree.loop.dispatch_reducer` (pure routing), every function
here reaches out to an *external* source of truth before deciding: the live
code-host state of a PR/MR, the ``RedMrFixAttempt`` idempotency ledger, or
the resolved effective settings. They are isolated from the pure reducer so a
test can pin or stub the seam without touching the routing tables, and so the
dispatcher module stays focused on the consult order.
"""

import logging
from typing import TYPE_CHECKING

from teatree.core.modelkit.phases import normalize_phase
from teatree.loop.dispatch_reducer import task_pr_url
from teatree.loop.dispatch_tables import STATUSLINE_ZONE_BY_KIND, ActionPayload, DispatchAction
from teatree.loop.review_claim_signals import cover_dispatched_mention, review_loop_enabled
from teatree.loop.scanners.base import ScanSignal, SignalPayload
from teatree.loop.scanners.pr_payload import head_sha as _extract_head_sha
from teatree.loop.scanners.repository_scope import review_grant_refusal

if TYPE_CHECKING:
    from teatree.core.models import RedMrFixAttempt

logger = logging.getLogger(__name__)

#: The display marker an untyped/empty spawn degrades to in :func:`spawn_display_name`.
#: A real phase agent is always ``t3:<type>``, so this never names a live phase agent.
GENERAL_PURPOSE_SUBAGENT = "general-purpose"

#: Head-SHA placeholder for a red PR whose real sha the scanner never carried. The claim
#: is keyed on ``(pr_url, sentinel)`` so at most ONE fix dispatches for that PR until a
#: real sha appears.
_BLANK_SHA_SENTINEL = "sha-unavailable"


def spawn_display_name(subagent: str, task_id: int) -> str:
    """The ``t3-<type>-<id>`` display name a dispatched sub-agent must carry.

    Every spawn is named after its phase agent type and the task it serves, so a
    spawned agent is attributable at a glance (``t3-coder-42``) and never an
    anonymous ``general-purpose`` one. The ``t3:`` namespace is folded to the
    ``t3-`` display prefix; an untyped/empty *subagent* degrades to the explicit
    ``general-purpose`` marker rather than an empty name.
    """
    agent_type = subagent.removeprefix("t3:").strip() or GENERAL_PURPOSE_SUBAGENT
    return f"t3-{agent_type}-{task_id}"


def review_target_is_dead(pr_url: str) -> bool:
    """Whether the loop must skip dispatching a reviewer for *pr_url*.

    A review note can never land on a merged or closed MR, so a provably
    MERGED/CLOSED target is dead. Fail-OPEN: anything indefinite still
    dispatches — see :func:`teatree.backends.loader.pr_is_merged_or_closed`.
    """
    from teatree.backends.loader import pr_is_merged_or_closed

    return pr_is_merged_or_closed(pr_url)


def _dispatch_answering(signal: ScanSignal) -> list[DispatchAction]:
    """Route an ``answering``-phase task to the ``t3:answerer`` skill.

    Mirrors the reviewer dual-dispatch: the inbound question becomes a
    ``t3:answerer`` agent invocation plus a statusline mirror so the user
    sees the pending answer before the agent acts. The answerer always drafts
    and waits for a human to approve (see ``skills/answerer/SKILL.md``
    § Approval Gate). ``coding``-phase task_needed signals are left to the statusline
    fallback — auto ticket creation from inbound chat is a separate
    decision pass (see ``IncomingEventsScanner``).
    """
    return [
        DispatchAction(kind="agent", zone="t3:answerer", detail=signal.summary, payload=signal.payload),
        DispatchAction(
            kind="statusline",
            zone=STATUSLINE_ZONE_BY_KIND.get(signal.kind, "action_needed"),
            detail=signal.summary,
            payload=signal.payload,
        ),
    ]


def gate_review_intent(signal: ScanSignal) -> list[DispatchAction] | None:
    """Gate a ``slack.review_intent`` dispatch on review-loop-enabled + live MR state.

    A review-intent dispatch is a claim on a colleague's review. Returning
    ``[]`` suppresses the reviewer dispatch for a signal reaching dispatch from
    any source (not only the scanner that already filters):

    * The review loop is stopped — queue none of them;
    * The target MR is already MERGED/CLOSED — a note can never land,
        so skip it (GitLab is the source of truth). Fails open on UNKNOWN.

    ``None`` lets the enabled, still-open case fall through to the generic
    ``AGENT_BY_KIND`` route.
    """
    pr_url = str(signal.payload.get("mr_url") or signal.payload.get("url") or "")
    return None if _review_can_dispatch(pr_url, signal.payload) else []


def _review_can_dispatch(pr_url: str, payload: SignalPayload) -> bool:
    if not review_loop_enabled():
        return False
    if refusal := review_grant_refusal(pr_url):
        logger.info("%s", refusal)
        return False
    if review_target_is_dead(pr_url):
        cover_dispatched_mention(payload)
        return False
    return True


def dispatch_slack_message(signal: ScanSignal) -> list[DispatchAction] | None:
    pr_url = signal.payload.get("mr_url")
    return review_request_dispatch(signal, pr_url) if isinstance(pr_url, str) and pr_url else None


def dispatch_incoming_task(signal: ScanSignal) -> list[DispatchAction] | None:
    """Route an ``incoming_event.task_needed`` signal.

    A carried PR/MR URL means a review request regardless of the
    classifier's phase, so it precedes the ``answering`` fallback. An
    ``answering`` phase with no URL routes to the answerer; everything else
    falls through (``None``) to the statusline.
    """
    pr_url = task_pr_url(signal)
    if pr_url:
        return review_request_dispatch(signal, pr_url)
    if normalize_phase(str(signal.payload.get("phase", ""))) == "answering":
        return _dispatch_answering(signal)
    return None


def review_request_dispatch(signal: ScanSignal, pr_url: str) -> list[DispatchAction]:
    """Dual-dispatch a Slack review request to the reviewer agent.

    Shared by the polling path (``slack.mention``/``slack.dm``) and the
    webhook path (``incoming_event.task_needed`` carrying a PR URL):
    an independent ``t3:reviewer`` invocation plus a statusline mirror so
    the user sees the pending review before the agent acts. A review
    request is a review request regardless of the classifier's phase —
    this branch precedes the ``answering`` fallback so "can you review
    MR X" routes to a review, not the answerer.

    A reviewer dispatch is a claim on a colleague's review; when the
    review loop is stopped the loop must queue none of them. The single
    chokepoint every mention/DM/task review-request flows through, so the
    stopped-loop gate lives here rather than scattered across callers.

    The same chokepoint skips a review whose target MR is already
    MERGED/CLOSED (GitLab is the source of truth — a note can never land on
    one). Fails open on UNKNOWN so a transient API hiccup never drops a
    legitimate review.
    """
    if not _review_can_dispatch(pr_url, signal.payload):
        return []
    return [
        DispatchAction(
            kind="agent",
            zone="t3:reviewer",
            detail=f"Review request: {pr_url}",
            payload={**signal.payload, "url": pr_url},
        ),
        DispatchAction(
            kind="statusline",
            zone=STATUSLINE_ZONE_BY_KIND.get(signal.kind, "action_needed"),
            detail=signal.summary,
            payload=signal.payload,
        ),
    ]


def fix_kind_of(payload: ActionPayload) -> str:
    """Which un-mergeable condition this dispatch is for — the ledger's discriminator.

    ``my_pr.conflicted`` stamps ``fix_kind`` on its payload; capability D's
    ``my_pr.failed`` predates the field and carries none, so its absence means the
    CI-red lane. An unrecognised value falls back there too rather than claiming a
    slot no remedy owns.
    """
    from teatree.core.models import RedMrFixAttempt

    declared = str(payload.get("fix_kind") or "")
    return declared if declared in RedMrFixAttempt.Kind.values else RedMrFixAttempt.Kind.CI_RED


def claim_red_mr_fix(payload: ActionPayload) -> bool:
    """Idempotency claim for capability D's ``my_pr.failed`` fix dispatch.

    Called at PERSIST time (``persistence._handle_debug``), not at dispatch time: the
    claim rides the same ``transaction.atomic`` block that creates the debugging Task,
    so a dropped/failed persist rolls the claim back and the next tick retries — the
    marker is never spent before the action lands.

    Returns True when the ``(pr_url, head_sha, fix_kind)`` triple was not seen on a
    previous tick — the caller proceeds to create the Task. Returns False when the
    same head already has a recorded attempt of that kind — the statusline mirror
    still emitted at dispatch so the user sees the MR, but no new Task is created.
    The kind is part of the key because CI redness and a merge conflict are
    independent conditions with independent remedies: fixing one must not consume
    the other's dispatch slot at the same head.

    The real head sha is recovered from ``payload['raw']`` via the shared dual-forge
    helper when the top-level ``head_sha`` is blank; a still-blank sha claims the
    :data:`_BLANK_SHA_SENTINEL` keyed on ``pr_url`` (at most one dispatch per PR) and
    logs the instrumentation gap. A ``DatabaseError`` fails open (a missing migration
    must not silently drop the fix path) and logs at WARNING with the ``pr_url`` so the
    fail-open is visible and bounded.
    """
    from django.db import DatabaseError

    pr_url = str(payload.get("pr_url") or payload.get("url") or "")
    if not pr_url:
        return True
    sha = _scanned_head(payload)
    if not sha:
        logger.warning(
            "claim_red_mr_fix: no head sha for red PR %s — claiming sentinel (one dispatch, gap surfaced)",
            pr_url,
        )
        sha = _BLANK_SHA_SENTINEL
    try:
        from teatree.core.models import RedMrFixAttempt

        kind = fix_kind_of(payload)
        activity_key = payload.get("activity_key")
        if (
            kind == RedMrFixAttempt.Kind.REVIEW_FINDINGS
            and payload.get("head_finding") is not True
            and isinstance(activity_key, int)
            and activity_key > 0
        ):
            row = RedMrFixAttempt.claim_activity(
                pr_url=pr_url,
                head_sha=sha,
                note_id=activity_key,
                overlay=str(payload.get("overlay", "")),
                worktree_hint=str(payload.get("worktree_hint", "")),
            )
        else:
            row = RedMrFixAttempt.claim(
                pr_url=pr_url,
                head_sha=sha,
                kind=kind,
                overlay=str(payload.get("overlay", "")),
                worktree_hint=str(payload.get("worktree_hint", "")),
            )
    except DatabaseError:
        logger.warning("claim_red_mr_fix: DB error claiming %s — failing open (bounded)", pr_url)
        return True
    return row is not None


def red_mr_fix_already_claimed(payload: ActionPayload) -> bool:
    """Whether :func:`claim_red_mr_fix` would find this head's slot taken; read-only, and ``False`` wherever unsure."""
    return claimed_red_mr_fix(payload) is not None


def claimed_red_mr_fix(payload: ActionPayload) -> "RedMrFixAttempt | None":
    """The row holding this head's slot, as :func:`red_mr_fix_already_claimed` reads it."""
    from django.db import DatabaseError

    from teatree.core.models import RedMrFixAttempt

    pr_url = str(payload.get("pr_url") or payload.get("url") or "")
    kind = fix_kind_of(payload)
    if not pr_url or kind == RedMrFixAttempt.Kind.REVIEW_FINDINGS:
        return None
    try:
        return RedMrFixAttempt.objects.filter(
            pr_url=pr_url, head_sha=_scanned_head(payload) or _BLANK_SHA_SENTINEL, kind=kind
        ).first()
    except DatabaseError:
        return None


def _scanned_head(payload: ActionPayload) -> str:
    """The payload's head sha, else the one its raw forge PR dict carries, else ``""``."""
    if head := str(payload.get("head_sha") or ""):
        return head
    raw = payload.get("raw")
    return _extract_head_sha(raw) if isinstance(raw, dict) else ""
