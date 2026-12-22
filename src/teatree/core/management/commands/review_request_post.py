"""``t3 review-request post`` — sanctioned authorized review-request post.

One classifier-legible transaction:

0.  ``review_route_for_mr`` — a repository the factory reviews itself never
    gets a posted request. First, because the verdict is permanent and
    repo-level: no channel, forge probe, attestation or approval can turn it
    into a post, and — like the draft gate below — refusing before the dedup
    claim leaves no orphan ``ReviewRequestPost`` row to wedge every later post
    on ``already_claimed``.
1.  ``resolve_guard_target`` — resolves the postable token of the repository's
    own review channel. A repository declaring no channel, or a channel whose
    token is missing (e.g. a channel the bot token cannot post
    to), gets a bot→user DM draft via ``notify_user`` and the command
    exits with ``action=draft`` (exit 0), ``reason=no_review_channel_for_repo``
    or ``no_review_channel_or_token``. No channel post is made; no dedup claim
    is taken.
1b. R1 ``review_request_batch_gate`` — a member of a multi-merge-request unit
    of work waits until every open sibling is review-ready, so a reviewer is
    never handed a third of a change. Refuses before the dedup claim for the
    same orphan-claim reason as the draft gate.
2.  ``review_request_guard`` live-channel dedup
    (``should_post_review_request`` — takes the atomic ``ReviewRequestPost``
    claim internally). ``suppress`` → no post.
3.  ``require_on_behalf_approval`` — the single chokepoint. No recorded,
    unconsumed, exactly-scoped ``OnBehalfApproval`` → ``OnBehalfPostBlockedError``
    (its ``str`` already names the exact ``t3 review approve-on-behalf``
    remediation). On that refusal the just-created guard claim is rolled
    back (Risk-c: an orphan claim would make every future legitimate post
    suppress with ``already_claimed`` forever).
4.  Only then route the text through the send-proxy (allowlist +
    redaction + ``SendAudit``) and post it to the review channel. The route
    runs ahead of the approval's transaction, so a destination off the
    allowlist refuses ``send_blocked`` with its audit row kept; a body
    reporting no landed message (``ok:false``, or no ``ts``) raises inside the
    publish callback, so the consume and the audit roll back and the command
    refuses instead of claiming a post that never happened. Every exit that
    posted nothing, a transport raise or a missing backend included, rolls the
    dedup claim back, and a landed post finalizes the claim before the
    permalink read and the on-disk record.

``action``/``target`` are the canonical strings, derived once via
``canonical_mr_url`` so the dedup claim and the approval scope are
provably the same string.
"""

from typing import Annotated, NoReturn

import typer
from django_typer.management import TyperCommand, command

from teatree.core.backend_factory import messaging_from_overlay
from teatree.core.colleague_actions import REVIEW_REQUEST_POST
from teatree.core.egress_transport import egress_suppressed
from teatree.core.gates.review_request_authorship import owner_authorship as _owner_authorship
from teatree.core.gates.review_request_batch_gate import refusal_payload, work_group_batch_refusal
from teatree.core.gates.review_request_draft_gate import draft_refusal_reason
from teatree.core.gates.review_request_guard import (
    AUTHORSHIP_UNREADABLE,
    FOREIGN_AUTHOR,
    GuardTarget,
    canonical_mr_url,
    overlay_for_mr_url,
    resolve_guard_target,
    should_post_review_request,
)
from teatree.core.management.commands._review_request_ticket_gates import (
    OwnMergeRequest,
    own_merge_request,
    queue_a_missing_attestation,
)
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.models import Ticket
from teatree.core.on_behalf_egress import bot_route, gated_channel_wire_call, observed_channel_post, routed_channel_text
from teatree.core.on_behalf_gate_recorded import (
    OnBehalfPostBlockedError,
    on_behalf_block_message,
    require_on_behalf_approval,
)
from teatree.core.on_behalf_post_receipt import PublishedPost, notify_user_on_behalf_post, receipt_actor
from teatree.core.review import review_channel
from teatree.core.review.own_review_hold import HEAD_MOVED
from teatree.core.review.review_message_cache import persist_review_message
from teatree.core.review.review_request_text import render_review_request
from teatree.core.review.review_route import ReviewChannel, ReviewedByFactory, ReviewRoute, review_route_for_mr
from teatree.core.send_proxy import SendBlockedError
from teatree.loop.review_request_tracker import record_review_request_post
from teatree.loop.scanners.review_ask_gate import HEAD_UNREAD, bound_head, owning_ticket_id, review_gate_refusal
from teatree.on_behalf_gate import OnBehalfContext
from teatree.types import RawAPIDict
from teatree.utils.slack_links import SlackMessage
from teatree.utils.url_slug import pr_ref_from_url

_ACTION = REVIEW_REQUEST_POST


class _PostFailedError(RuntimeError):
    """Raised INSIDE the ``publish`` callback so the transaction rolls the consume and the audit back."""


class _HeadMovedError(_PostFailedError):
    """The forge's head moved, or could not be read, after the request was judged: raised before the wire call."""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


def _unmoved_or_raise(own: OwnMergeRequest, canonical: str) -> None:
    if not (now := own.head_now(canonical)):
        raise _HeadMovedError(HEAD_UNREAD[1], reason=HEAD_UNREAD[0])
    if now != own.head:
        msg = f"request review waits: {canonical} moved off {own.head[:12]}; the next pass judges its new head"
        raise _HeadMovedError(msg, reason=HEAD_MOVED)


def _posted_or_raise(response: RawAPIDict) -> RawAPIDict:
    """Return the Slack body, or raise when it reports no landed message.

    Slack hands an API-level failure back as ``{"ok": false, "error": ...}``
    rather than raising — ``_scope_guarded`` even short-circuits a known-missing
    scope with no HTTP call — and only a raise inside ``publish`` undoes the
    single-use approval and the audit. An absent ``ts`` fails the same way: it
    is what ``record_review_request_post`` finalizes the dedup claim with.
    """
    if response.get("ok") is True and str(response.get("ts", "")):
        return response
    detail = response.get("error") or "no message timestamp in the response"
    msg = f"review-request post did not land: {detail}"
    raise _PostFailedError(msg)


#: The subject when no title is known: the post and a draft both use the merge request's checked live title.
_DEFAULT_TITLE = "Please review"


def _iid_from_mr(canonical: str) -> str:
    """Last numeric path segment of the canonical MR URL — the MR iid, fallback only."""
    for segment in reversed(canonical.split("/")):
        if segment.isdigit():
            return segment
    return canonical.rsplit("/", 1)[-1]


def _ticket_iid_for(canonical: str, ticket_id: str) -> str:
    """The TICKET iid the review-message cache is keyed by — never the MR iid.

    ``mr_review_messages.json`` lives under ``tickets/<ticket-iid>/``; keying it
    on the MR URL's numeric segment (the MR iid) filed it under the wrong ticket
    dir. Resolve the owning ticket's ``issue_number`` from the effective ticket id
    (``--ticket-id``, else the ticket that owns the MR). Only when no ticket exists
    does it fall back to the MR-URL segment.
    """
    ticket = _resolve_ticket(ticket_id)
    if ticket is not None:
        return ticket.issue_number or str(ticket.pk)
    return _iid_from_mr(canonical)


def _resolve_ticket(ticket_id: str) -> "Ticket | None":
    if not ticket_id.strip():
        return None
    try:
        return Ticket.objects.resolve(ticket_id)
    except Ticket.DoesNotExist:
        return None


def _repository_of(canonical: str) -> str:
    ref = pr_ref_from_url(canonical)
    return ref.slug if ref else canonical


class Command(TyperCommand):
    @command()
    def handle(
        self,
        mr_url: Annotated[str, typer.Option("--mr-url", help="Canonical MR/PR URL to post.")],
        approver: Annotated[str, typer.Option("--approver", help="User id that recorded the approval.")],
        ticket_id: Annotated[
            str,
            typer.Option("--ticket-id", help="Ticket pk of the attestation (default: the MR's owning ticket)."),
        ] = "",
        head_sha: Annotated[
            str,
            typer.Option("--head-sha", help="The head the caller saw; the request binds to the live head."),
        ] = "",
    ) -> None:
        """Post a review request after the factory's own review of the head + dedup + approval.

        Machine-legible: prints a single JSON dict (``action`` is
        ``post``/``draft``/``suppress``/``refused``) and uses exit codes —
        ``0`` post/draft/suppress, ``2`` refused (a factory-reviewed repo, the
        factory's own review holding or not yet covering the head, an earlier
        head's hold note still standing, its own text failing its overlay's
        check once the factory rewrote it, no recorded approval, a draft MR, an
        unreadable draft state, a work group holding this member back, a review
        channel off the send-proxy allowlist, or a post the transport did not
        land). A missing anti-vacuity attestation holds nothing: its attesting
        review is queued.
        """
        _ = approver  # the approver is bound at approve-on-behalf record time.
        canonical = canonical_mr_url(mr_url)

        overlay_name = self._attributed_overlay(canonical)
        # A factory-reviewed repo outranks every gate below: those all ask whether
        # THIS attempt may post, and the answer here is that no attempt ever may.
        route = review_route_for_mr(canonical, overlay_name=overlay_name)
        if route is ReviewedByFactory.THE_FACTORY:
            self._emit(
                {"action": "refused", "reason": "factory_reviewed_repo", "mr_url": canonical},
                exit_code=2,
            )

        ticket_id = ticket_id.strip() or owning_ticket_id(canonical)
        head_sha = self._bound_head(canonical, overlay_name)
        self._refuse_unless_ours_and_ready(canonical, overlay_name)
        if review_gate := review_gate_refusal(ticket_id, head_sha, mr_url=canonical, overlay_name=overlay_name):
            self._emit_refusal(review_gate, canonical)
        ref = pr_ref_from_url(canonical)
        queue_a_missing_attestation(ticket_id, head_sha, repo=ref.slug if ref else "")
        own = own_merge_request(ticket_id, head_sha, mr_url=canonical, overlay_name=overlay_name)
        if own.refusal is not None:
            self._emit_refusal(own.refusal, canonical)
        target = self._postable_target(route, mr_url=canonical, title=own.title, overlay_name=overlay_name)

        decision = should_post_review_request(mr_url=canonical, target=target, overlay=overlay_name)
        if not decision.should_post:
            self._emit(
                {
                    "action": "suppress",
                    "reason": decision.reason,
                    "permalink": decision.permalink,
                    "mr_url": canonical,
                },
                exit_code=0,
            )
        # Peek (non-consuming) so an unapproved post refuses early — before
        # any wire call — and the orphan guard claim is rolled back. The
        # consume happens atomically with the post below, never here.
        context = OnBehalfContext(overlay=overlay_name or None, own_mr=True, target=canonical)
        blocked = on_behalf_block_message(canonical, _ACTION, context=context)
        if blocked:
            self._rollback_orphan_claim(canonical)
            self.stdout.write(blocked)
            self._emit(
                {"action": "refused", "reason": "on_behalf_not_approved", "mr_url": canonical},
                exit_code=2,
            )

        self._publish(canonical=canonical, target=target, own=own, ticket_id=ticket_id, overlay_name=overlay_name)

    def _publish(
        self, *, canonical: str, target: GuardTarget, own: OwnMergeRequest, ticket_id: str, overlay_name: str
    ) -> NoReturn:
        """Consume the approval, post, and record the message — the tail after every gate."""
        messaging = messaging_from_overlay(overlay_name or None)
        # A noop transport drops the payload and answers ``{}``: no post, so no
        # approval may be burned for it — the same outcome as no backend at all.
        if messaging is None or getattr(type(messaging), "is_noop", False):
            self._rollback_orphan_claim(canonical)
            self._emit(
                {"action": "suppress", "reason": "no_messaging_backend", "mr_url": canonical},
                exit_code=0,
            )

        # One read: the post and its receipt name the same identity.
        route = bot_route(_ACTION)
        try:
            text = render_review_request(own.title or _DEFAULT_TITLE, canonical, overlay=overlay_name)
            # Routed ahead of the approval's transaction, so a refused destination keeps its SendAudit row.
            routed = routed_channel_text(target=canonical, action=_ACTION, channel=target.channel_id, text=text)
            # consume + post + audit atomic: a failed post rolls back the
            # consume and writes no audit; a BLOCK racing in after the peek
            # raises here and posts nothing.
            resp = review_channel.send(
                review_channel.ReviewChannelMessage(
                    kind=review_channel.Kind.REQUEST,
                    channel=target.channel_id,
                    text=routed,
                    mr_urls=(canonical,),
                    overlay=overlay_name,
                ),
                messaging=messaging,
                publish=lambda: require_on_behalf_approval(
                    target=canonical,
                    action=_ACTION,
                    context=OnBehalfContext(overlay=overlay_name or None, own_mr=True, target=canonical),
                    publish=lambda: _posted_or_raise(
                        observed_channel_post(
                            target=canonical,
                            action=_ACTION,
                            channel=target.channel_id,
                            publish=lambda: (
                                _unmoved_or_raise(own, canonical)
                                or gated_channel_wire_call(
                                    messaging, channel=target.channel_id, text=routed, route=route
                                )
                            ),
                        ),
                    ),
                ),
            )
        except review_channel.ReviewChannelRefusedError as err:
            self._refuse_unposted(canonical, err, reason="review_channel_rule")
        except OnBehalfPostBlockedError as err:
            self._refuse_unposted(canonical, err, reason="on_behalf_not_approved")
        except _HeadMovedError as err:
            self._refuse_unposted(canonical, err, reason=err.reason)
        except _PostFailedError as err:
            self._refuse_unposted(canonical, err, reason="post_failed")
        except SendBlockedError as err:
            self._refuse_unposted(canonical, err, reason="send_blocked")
        except Exception:
            self._rollback_orphan_claim(canonical)
            raise
        ts = str(resp.get("ts", ""))

        # Finalize the guard's claim. ``should_post_review_request``
        # took the ``ReviewRequestPost`` get_or_create claim with an empty
        # ``slack_thread_ts``; without stamping the posted ts here the row
        # keeps the unposted-orphan shape ``_claim_or_reclaim`` reclaims after
        # ``_CLAIM_RACE_WINDOW`` — a later re-attempt would post a duplicate
        # to the review channel. First after the
        # post, so nothing that can still raise leaves a landed message unclaimed.
        record_review_request_post(
            mr_url=canonical,
            slack_channel_id=target.channel_id,
            slack_thread_ts=ts,
            overlay=overlay_name,
        ).mark_posted_here()
        previewed = egress_suppressed()
        permalink = "" if previewed else messaging.get_permalink(channel=target.channel_id, ts=ts)

        from django.utils import timezone

        if not previewed:
            persist_review_message(
                mr_url=canonical,
                iid=_ticket_iid_for(canonical, ticket_id),
                permalink=permalink,
                channel=target.channel_id,
                when=timezone.now(),
            )
        notify_user_on_behalf_post(
            post=PublishedPost(
                target=canonical,
                action=_ACTION,
                destination=f"review channel {target.channel_id}",
                artifact_url=permalink or canonical,
                summary=text,
                message=None if previewed else SlackMessage(target.channel_id, ts, permalink=permalink),
            ),
            actor=receipt_actor(route),
        )
        self._emit(
            {"action": "post", "permalink": permalink, "mr_url": canonical},
            exit_code=0,
        )

    def _postable_target(self, route: ReviewRoute, *, mr_url: str, title: str, overlay_name: str) -> GuardTarget:
        """The token-bearing target of the repository's own channel, else a bot→user DM draft and the exit.

        A repository declaring no channel, or one the bot holds no token for (e.g. a channel that
        requires a user xoxp token), gets the user a draft to forward manually. Never silently suppressed.
        """
        channel = route if isinstance(route, ReviewChannel) else None
        target = resolve_guard_target(channel.channel_id, channel.name, overlay_name=overlay_name) if channel else None
        if target is None:
            sent = self._draft_dm_fallback(mr_url=mr_url, title=title, channel_declared=channel is not None)
            self._emit(
                {
                    "action": "draft" if sent else "suppress",
                    "reason": "no_review_channel_or_token" if channel else "no_review_channel_for_repo",
                    "mr_url": mr_url,
                },
                exit_code=0,
            )
        return target

    @staticmethod
    def _draft_dm_fallback(*, mr_url: str, title: str, channel_declared: bool) -> bool:
        """DM the user a draft review-request when no channel can take it, so the human review is never lost.

        Returns the ``notify_user`` bool — ``True`` when the DM actually
        landed, ``False`` when no backend / user_id is configured (NOOP). The
        caller emits ``action=draft`` only on ``True``; ``False`` falls back to
        ``action=suppress`` so a genuinely-undeliverable fallback stays loud
        instead of masquerading as a draft.
        """
        from teatree.core.notify import NotifyKind, notify_user

        canonical = canonical_mr_url(mr_url)
        if channel_declared:
            why, key = "The review channel is unpostable (no token can post there).", "review_request_draft"
        else:
            why = f"No review channel is declared for {_repository_of(canonical)}; adding its row routes its requests."
            key = "review_request_unrouted"
        draft = render_review_request(title or _DEFAULT_TITLE, canonical, overlay="")
        return notify_user(
            f"{why} Please forward this review request manually:\n\n{draft}",
            kind=NotifyKind.INFO,
            idempotency_key=f"{key}:{canonical}",
            audience=NotifyAudience.COLLEAGUE_ACTION,
        )

    def _refuse_unless_ours_and_ready(self, canonical: str, overlay_name: str) -> None:
        """Refuse a draft, a work group holding this member back, or a merge request not proven ours.

        Each refuses before anything is armed, queued or claimed: a colleague's merge request never gets our review.
        """
        # A draft MR is not ready for review, and an UNREADABLE draft state cannot rule one out: failing closed here is
        # what keeps "mark it Draft to hold the batch" working when the forge probe cannot be answered.
        if draft_refusal := draft_refusal_reason(canonical, overlay_name=overlay_name):
            self._emit({"action": "refused", "reason": draft_refusal, "mr_url": canonical}, exit_code=2)
        # R1 batch gate: a member of a work group waits for its siblings.
        if (batch_refusal := work_group_batch_refusal(canonical, overlay_name=overlay_name)) is not None:
            self._emit(refusal_payload(batch_refusal, mr_url=canonical), exit_code=2)
        authorship = _owner_authorship(canonical, overlay_name)
        if authorship is not True:
            reason = FOREIGN_AUTHOR if authorship is False else AUTHORSHIP_UNREADABLE
            self._emit({"action": "refused", "reason": reason, "mr_url": canonical}, exit_code=2)

    def _bound_head(self, mr_url: str, overlay_name: str) -> str:
        """The merge request's live head, which every gate and the post bind to; a caller's head is only its view."""
        head = bound_head(mr_url, overlay_name=overlay_name)
        if not head:
            self._emit_refusal(HEAD_UNREAD, mr_url)
        return head

    def _emit_refusal(self, refusal: tuple[str, str], mr_url: str) -> NoReturn:
        reason, message = refusal
        self.stdout.write(message)
        self._emit({"action": "refused", "reason": reason, "mr_url": mr_url, "detail": message}, exit_code=2)

    def _refuse_unposted(self, canonical: str, err: Exception, *, reason: str) -> NoReturn:
        """Refuse a post that did not land, outside its rolled-back transaction."""
        self._rollback_orphan_claim(canonical)
        self.stdout.write(str(err))
        self._emit({"action": "refused", "reason": reason, "mr_url": canonical}, exit_code=2)

    @staticmethod
    def _rollback_orphan_claim(canonical: str) -> None:
        """Delete the guard's just-created ``ReviewRequestPost`` claim on every exit that posted nothing.

        Risk-c: ``should_post_review_request`` already took the atomic
        ``get_or_create`` claim before the post. If a refusal, a send-proxy
        block or a transport raise leaves that row, every later pass reads
        it as a request and every later post suppresses with
        ``already_claimed``. Only delete a claim that has no posted
        message yet (``done_at`` unset and no thread ts) — never reconcile
        away a real prior post the guard reconciled.
        """
        from teatree.core.models import ReviewRequestPost

        ReviewRequestPost.objects.filter(
            mr_url=canonical,
            done_at__isnull=True,
            slack_thread_ts="",
        ).delete()

    def _attributed_overlay(self, mr_url: str) -> str:
        """The overlay owning *mr_url*, refusing rather than recording an orphan row.

        The nag, the resume and the merge-react all select by concrete overlay name,
        so a row written with an empty one is followed up by none of them, ever.
        """
        overlay_name = overlay_for_mr_url(mr_url)
        if not overlay_name:
            self._emit(
                {"action": "refused", "reason": "overlay_unattributable", "mr_url": mr_url},
                exit_code=2,
            )
        return overlay_name

    def _emit(self, payload: RawAPIDict, *, exit_code: int) -> NoReturn:
        """Print the single machine-legible JSON dict, then exit.

        Always raises ``SystemExit`` (``0`` post/suppress, ``2`` refused) so
        the handle body has one uniform terminator and no dead ``return``.
        """
        import json

        self.stdout.write(json.dumps(payload))
        raise SystemExit(exit_code)
