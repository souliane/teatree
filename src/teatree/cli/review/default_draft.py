"""Default-draft helpers for ``t3 review post-comment``.

Module-level helpers kept out of :mod:`teatree.cli.review` so the
GitLab-MR review mechanics module stays under the OOP/LOC ceiling
(``scripts/hooks/check_module_health.py``) after the default flip:

* :func:`publish_live_post` — chokepoint that consumes the Slack-recorded
    :class:`~teatree.core.models.live_post_approval.LivePostApproval` in the
    same transaction as the ``post_comment(..., live=True)`` publish it
    guards; returns the user-facing refusal message on a miss.
* :func:`notify_draft_created` — fire-and-forget Slack DM with the
    clickable MR link, emitted once per MR *revision* (coalescing every
    default-draft comment against one head into a single terse line, not
    one essay per comment; a later round re-notifies).
* :func:`resolve_reviewed_head_sha` — best-effort reviewed HEAD SHA that
    keys :func:`notify_draft_created`'s per-revision coalescing.

The shape mirrors :mod:`teatree.cli.review.on_behalf` exactly: the
service method calls a thin module helper that owns the lazy ORM
import. Keeping these out of the service class keeps the per-class
method count under the OOP cap.
"""

from collections.abc import Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import httpx

from teatree.backends.gitlab.inline_position import fetch_diff_refs
from teatree.cli.review.on_behalf import LivePostBlockedResult

if TYPE_CHECKING:
    from teatree.backends.gitlab.api import GitLabAPI


def publish_live_post(
    *, repo: str, mr: int, publish: Callable[[], tuple[str, int]], token_required: bool = True
) -> tuple[str, int]:
    """Consume the single-use live-post token in ONE transaction with *publish*.

    The token is the user's one authorisation for this live, colleague-visible
    comment, so only a post that LANDED may burn it: a missing/stale token, a
    raising publish, and a publish reporting ``(message, rc != 0)`` all leave it
    unconsumed for the retry. Its own atomic is load-bearing because
    :func:`~teatree.cli.review.on_behalf.publish_on_behalf` opens one only under a
    forbidding posture — under a permitting one the publish runs
    untransacted, and an eager consume there burned the approval on a failed post.

    *token_required* is the caller's already-resolved verdict
    (:class:`~teatree.cli.review.authorize.LiveAuthorization`), not a second opinion:
    ``False`` under a permitting posture and for a recorded on-behalf authorization, where
    ``resolve_live_authorization`` has already declared the post authorized with no token
    at all — a PROCEED a named action of a narrower preset produced still arrives here
    with the requirement ON. Asserting the token
    independently of that verdict made the live path declare a post authorized and
    refuse it one call later. It defaults ON, so every caller
    that has resolved nothing is gated exactly as before.
    """
    from django.db import transaction

    from teatree.cli.review.audit import gitlab_mr_url
    from teatree.cli.review.forge_target import resolve_base_url
    from teatree.core.gates.live_post_gate import LivePostBlockedError, require_live_post_approval

    with transaction.atomic():
        if token_required:
            try:
                require_live_post_approval(
                    mr_url=f"{repo}!{mr}",
                    review_url_supplier=lambda: gitlab_mr_url(resolve_base_url(repo), repo, mr),
                )
            except LivePostBlockedError as blocked:
                return LivePostBlockedResult(str(blocked), 1)
        result = publish()
        if result[1]:
            transaction.set_rollback(True)
        return result


def notify_draft_created(*, repo: str, mr: int, mr_url: str, reviewed_head_sha: str) -> None:
    """DM the user ONCE PER MR REVISION when default-draft ``post-comment`` notes land.

    Fire-and-forget — never raises into the caller. The idempotency key is
    scoped to the MR *and the reviewed head* —
    ``post_comment_draft:{repo}!{mr}:{discriminator}`` — so every draft comment
    posted against the same MR revision coalesces into a single DM through the
    ``BotPing`` ledger's SENT-idempotency no-op: one terse line per review
    pass, never one essay per comment.

    Keying on the revision (``reviewed_head_sha``), not the bare MR, is what
    lets a LATER review round re-notify. A SENT ``BotPing`` row is permanent
    (no TTL / purge), so a bare per-MR key would silently suppress every future
    round's DM once the first landed — the user would never hear that
    round-two drafts are waiting. When the head SHA can't be resolved (a
    transient API failure, or a non-GitLab surface) the discriminator degrades
    to the UTC day, so the key never collapses to that permanently-suppressing
    per-MR form and a next-day re-review still re-notifies.

    The body is exactly one line naming the merge request by its title as a link, and the ``INFO`` kind
    supplies the ``:information_source:`` marker. No per-comment breakdown, no publish/discard instructions.
    """
    from teatree.core.modelkit.notify_policy import NotifyAudience
    from teatree.core.models.owner_card_subject import merge_request_subject
    from teatree.core.notify import NotifyKind
    from teatree.messaging import notify_with_fallback

    discriminator = reviewed_head_sha or datetime.now(tz=UTC).strftime("%Y-%m-%d")
    notify_with_fallback(
        f"Posted draft comments on {merge_request_subject(mr_url).link()}",
        kind=NotifyKind.INFO,
        idempotency_key=f"post_comment_draft:{repo}!{mr}:{discriminator}",
        audience=NotifyAudience.COLLEAGUE_ACTION,
    )


def resolve_reviewed_head_sha(api: "GitLabAPI", repo: str, mr: int) -> str:
    """Best-effort reviewed HEAD SHA for :func:`notify_draft_created`'s discriminator.

    Reuses :func:`teatree.backends.gitlab.inline_position.fetch_diff_refs` (a single MR GET)
    and returns its ``head_sha``. Returns ``""`` on any lookup failure — a
    transport/status error (``httpx.HTTPError``) or a malformed body
    (``ValueError`` from ``response.json()``) — so the caller degrades to the
    UTC-day discriminator. Never raises: the after-post DM is a courtesy
    receipt and a head-SHA hiccup must not break the already-successful draft
    post.
    """
    try:
        diff_refs, _ = fetch_diff_refs(api, repo.replace("/", "%2F"), mr)
    except (httpx.HTTPError, ValueError):
        return ""
    return diff_refs.get("head_sha", "") if diff_refs else ""
