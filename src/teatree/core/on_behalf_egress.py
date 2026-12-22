"""The single cohesive owner of colleague-surface Slack on-behalf egress.

Every Slack post or reaction made *under the user's identity on a
colleague surface* goes through :class:`OnBehalfSlackEgress`. One instance
wraps one :class:`~teatree.core.backend_protocols.MessagingBackend`; each
public method runs the identical fixed sequence in one place:

1.  classify the destination self-vs-colleague via the backend's ``route_token`` classifier;
2.  a *self* destination (the user's own DM) → post it with
    ``post_message`` and return — ungated and unaudited, because a
    bot→user / self-ack is never an on-behalf post;
3.  a *colleague/channel* destination → :func:`require_on_behalf_approval`
    *before* the wire call (a BLOCK verdict with no recorded approval
    raises :class:`OnBehalfPostBlockedError` and nothing posts), then the
    routed wire call (``post_routed`` / ``react_routed``), then
    :func:`notify_user_on_behalf_post` — but only on a *real* successful
    publish (``ok`` truthy), never on ``already_reacted`` or ``ok:false``.
    A wire call that placed nothing (``ok:false``, ``already_reacted``
    included, or an empty body) rolls the gate's approval consume and audit
    back, so the single-use approval survives for a retry.

It reuses the three existing seams verbatim — the pre-gate
(:mod:`teatree.core.on_behalf_gate_recorded`), the after-receipt audit
(:mod:`teatree.core.on_behalf_post_receipt`), and the backend's ``route_token`` / ``post_routed`` /
``react_routed`` — adding no new gate
logic, no new audit ledger, no new model/setting/protocol.

The methods return the raw Slack body so callers keep their existing
``ok`` / ``error`` / ``already_reacted`` / ``missing_scope`` mapping;
transport exceptions propagate to each caller's existing ``try``/``except``.

Scope is *only* colleague Slack post/react. It does not own bot→user DM
sinks (``notify_user``, ``reply_transport.post_dm``) — already
correct and ungated by design — the FSM
``signals.py`` reactions (already gate+audit-correct on the separate
``slack_reactions`` single-bot-token transport), or the GitLab
approve/comment paths (already gated via ``check_on_behalf``).

Home is :mod:`teatree.core`: both the gate and the audit already live
here, and ``MessagingBackend``/``RawAPIDict`` are owned by ``teatree.core``
/``teatree.types`` — no edge into ``teatree.backends``.
"""

import logging
from collections.abc import Callable
from dataclasses import replace

from teatree.core.backend_protocols import MessagingBackend
from teatree.core.backend_registry import slack_owner_dm_only_pinned
from teatree.core.colleague_actions import REVIEW_REQUEST_POST, REVIEW_REQUEST_RESUME_POST
from teatree.core.egress_transport import EgressKind, run_egress_transport, suppress_on_behalf_egress
from teatree.core.on_behalf_gate_recorded import (
    OnBehalfPostBlockedError,
    owner_voice_permitted,
    require_on_behalf_approval,
    resolve_posture_verdict,
)
from teatree.core.on_behalf_post_receipt import (
    PublishedPost,
    ReceiptActor,
    landed_message,
    notify_user_on_behalf_post,
    receipt_actor,
)
from teatree.core.publishing.egress_observer import (
    EgressAttempt,
    EgressDestination,
    EgressOutcome,
    observe_on_behalf_egress,
    report_egress,
    reporting_egress_errors,
)
from teatree.core.publishing.own_reactions import reacts_as_bot
from teatree.core.publishing.slack_blocks import blocks_kwarg
from teatree.core.send_proxy import SendBlockedError, SendChannel, SendRequest, SendVerdict, route_send
from teatree.on_behalf_gate import OnBehalfContext, OnBehalfVerdict, on_behalf_authorship_refusal
from teatree.types import WRITE_REFUSED_FOR_GOOD, MessagingWriteRefusedError, RawAPIDict

logger = logging.getLogger(__name__)

CLI_NOTIFY_POST_ACTION = "cli_notify_post"
_ASKED_IN_THE_OWNERS_NAME = frozenset({REVIEW_REQUEST_POST, REVIEW_REQUEST_RESUME_POST})


def routed_channel_text(*, target: str, action: str, channel: str, text: str) -> str:
    """The text a gated caller may post to *channel*, send-proxied ahead of its approval gate.

    Outside the gate's transaction on purpose: a refusal raised inside it rolls the ``SendAudit`` row back.
    """
    with reporting_egress_errors(target, action, EgressKind.POST, destination=EgressDestination(channel=channel)):
        return _route_colleague_send(_colleague_post(channel, text, action=action, target=target)).payload


def observed_channel_post(*, target: str, action: str, channel: str, publish: Callable[[], RawAPIDict]) -> RawAPIDict:
    """A gated caller's own channel post, suppressed and reported by a preview exactly as this egress's are."""
    destination = EgressDestination(channel=channel)
    with reporting_egress_errors(target, action, EgressKind.POST, destination=destination):
        response = run_egress_transport(target, action, EgressKind.POST, publish)
    return report_egress(target, action, EgressKind.POST, response, destination=destination)


def gated_channel_wire_call(
    messaging: MessagingBackend, *, channel: str, text: str, route: dict[str, bool]
) -> RawAPIDict:
    """The wire call of a gated channel post, under the identity *route* names."""
    if route:
        return messaging.post_routed(channel=channel, text=text, as_bot=route["as_bot"])
    return messaging.post_message(channel=channel, text=text, thread_ts="")


class _PublishDidNotLandError(Exception):
    """Carries the raw body of a wire call that did not put the artifact on the surface.

    Raised INSIDE the gate's ``publish`` callback so its ``transaction.atomic``
    rolls the approval consume and the audit back — a Slack ``ok:false``
    must not spend a single-use approval or record a post that never landed.
    """

    def __init__(self, response: RawAPIDict) -> None:
        super().__init__(str(response.get("error") or "no response"))
        self.response = response


#: What the egress reports when the wire call never ran: the backend resolved no token for
#: the destination — an overlay with no Slack transport, or no user-OAuth token for a
#: colleague surface. Named here once, so no caller prints it as ``unknown_error``.
NO_TOKEN_FOR_DESTINATION: RawAPIDict = {"ok": False, "error": "no_token_for_destination"}


def _publish_or_rollback(publish: Callable[[], RawAPIDict]) -> RawAPIDict:
    """Run *publish* and raise :class:`_PublishDidNotLandError` unless it placed the artifact.

    ``already_reacted`` placed nothing (the emoji may be a colleague's), so it spends no approval and is not audited.
    An empty body (no token resolved) is reported as :data:`NO_TOKEN_FOR_DESTINATION`.
    """
    response = publish()
    if response.get("ok"):
        return response
    raise _PublishDidNotLandError(response or dict(NO_TOKEN_FOR_DESTINATION))


class OnBehalfSlackEgress:
    """Gate→route→emit→audit for one colleague-surface Slack post/react.

    Constructed inline from the ``MessagingBackend`` each call site already
    holds — no singleton, no factory, no DI container, same lifetime as the
    backend it wraps.
    """

    def __init__(self, messaging: MessagingBackend) -> None:
        self._messaging = messaging

    def _is_self_dm(self, channel: str) -> bool:
        """True when *channel* is the user's own DM, via the backend's classifier.

        Reuses the single destination test rather than inventing a
        second classifier: the on-behalf carve-out boundary and the
        token-routing boundary are the same line of truth, so a colleague's
        ``D…`` id can never be mistaken for self. Fail-closed: unknown
        surface (no ``route_token`` accessor) is treated as colleague surface
        with explicit logging of the surface name to aid debugging.
        """
        if getattr(self._messaging, "route_token", None) is None:
            logger.warning("unclassifiable surface (no route_token): %s — treating as colleague surface", channel)
            return False
        # Resolved by name, like the ``route_token`` probe above: ``_is_self_dm`` is a
        # backend-private helper the MessagingBackend protocol does not declare.
        is_self_dm = getattr(self._messaging, "_is_self_dm", None)
        return bool(is_self_dm(channel)) if callable(is_self_dm) else False

    def _acting_identity(self, channel: str, route: dict[str, bool]) -> ReceiptActor:
        """Who the wire call went out as: the token the backend selected, else the one the route asked for."""
        routed_as_bot = getattr(self._messaging, "routed_as_bot", None)
        if not callable(routed_as_bot):
            return receipt_actor(route)
        return "bot" if routed_as_bot(channel, as_bot=bool(route.get("as_bot"))) else "owner"

    # ast-grep-ignore: ac-django-no-complexity-suppressions
    def react(  # noqa: PLR0913 — colleague-egress chokepoint; each kwarg is a documented gate/route/audit input, kwargs-only.
        self,
        *,
        channel: str,
        ts: str,
        emoji: str,
        target: str,
        action: str,
        destination: str = "",
        artifact_url: str = "",
        summary: str = "",
        context: OnBehalfContext | None = None,
        receipt: bool = True,
        own_reaction: bool = False,
    ) -> RawAPIDict:
        """React on *channel*'s message, gated+audited on a colleague surface.

        Self-DM: react raw via ``react_routed`` and return (ungated,
        unaudited). Colleague/channel: gate first (raises
        :class:`OnBehalfPostBlockedError` on BLOCK with no recorded
        approval, before any wire call), react, then DM the after-receipt
        notice only when the reaction *really* landed (``ok`` truthy — never
        on ``already_reacted`` or ``ok:false``) and *receipt* is set. Returns the raw Slack body.

        *own_reaction* is the factory's own tick: it goes out under the account its own reactions take, and a
        backend refusing it before the wire answers like Slack's refusal; anyone else's reaction it refuses raises each
        time. Every other permanent refusal is recorded and not sent again.
        """
        egress_location = EgressDestination(channel=channel, thread=ts)
        with reporting_egress_errors(target, action, EgressKind.REACTION, destination=egress_location):
            from teatree.core.publishing.reaction_claims import ReactionRefusal, ReviewRootAuthor, judge_reaction

            refusal = ReactionRefusal(channel, ts, emoji)
            if response := refusal.recorded_response():
                return report_egress(target, action, EgressKind.REACTION, response, destination=egress_location)
            judgement = judge_reaction(
                channel=channel, ts=ts, emoji=emoji, author=ReviewRootAuthor.from_backend(self._messaging, channel, ts)
            )
            emoji = judgement.enforce()
            if self._is_self_dm(channel):
                response = run_egress_transport(
                    target,
                    action,
                    EgressKind.REACTION,
                    lambda: self._messaging.react_routed(channel=channel, ts=ts, emoji=emoji),
                )
                return report_egress(target, action, EgressKind.REACTION, response, destination=egress_location)
            sent = _route_colleague_send(_colleague_post(channel, f":{emoji}:", action=action, target=target))
            acknowledgement = judgement.acknowledges_known_message and _posture_holds(action, context)
            # One read: the reaction and its receipt name the same identity.
            if own_reaction:
                route = {"as_bot": reacts_as_bot(self._messaging, channel)}
            else:
                route = {"as_bot": True} if acknowledgement else bot_route()
            # Only the bot's own acknowledgement skips the gate: one in the owner's voice is asked like any other.
            bots_own_acknowledgement = acknowledgement and route.get("as_bot", False)

            def wire() -> RawAPIDict:
                return self._messaging.react_routed(channel=channel, ts=ts, emoji=emoji, **route)

            def publish() -> RawAPIDict:
                return _publish_or_rollback(lambda: run_egress_transport(target, action, EgressKind.REACTION, wire))

            try:
                response = (
                    publish()
                    if bots_own_acknowledgement
                    else require_on_behalf_approval(target=target, action=action, context=context, publish=publish)
                )
            except (_PublishDidNotLandError, MessagingWriteRefusedError) as unlanded:
                if isinstance(unlanded, MessagingWriteRefusedError) and not own_reaction:
                    raise
                response = unlanded.response if isinstance(unlanded, _PublishDidNotLandError) else unlanded.answer
                error = str(response.get("error") or "")
                if error in WRITE_REFUSED_FOR_GOOD:
                    refusal.record_permanent_refusal(error, target_url=target)
                    sent.record_refusal()
            if response.get("ok") and receipt and not bots_own_acknowledgement:
                notify_user_on_behalf_post(
                    post=PublishedPost(
                        target=target,
                        action=action,
                        destination=destination or channel,
                        artifact_url=artifact_url or channel,
                        summary=summary or f":{emoji}:",
                        message=landed_message(self._messaging, channel=channel, ts=ts),
                    ),
                    actor=self._acting_identity(channel, route),
                )
            return report_egress(target, action, EgressKind.REACTION, response, destination=egress_location)

    # ast-grep-ignore: ac-django-no-complexity-suppressions
    def post(  # noqa: PLR0913 — colleague-egress chokepoint; each kwarg is a documented gate/route/audit input, kwargs-only.
        self,
        *,
        channel: str,
        text: str,
        target: str,
        action: str,
        thread_ts: str = "",
        destination: str = "",
        summary: str = "",
        context: OnBehalfContext | None = None,
        receipt: bool = True,
        as_bot: bool = False,
        exact: bool = False,
        blocks: list[RawAPIDict] | None = None,
    ) -> RawAPIDict:
        """Post to *channel*, gated+audited on a colleague surface.

        *as_bot* posts under the bot token whatever the posture, and *exact* refuses a text the send-proxy would
        change, so an approved text goes out byte for byte. *blocks* are read by the send-proxy with the text and
        always go out exactly, because a redaction cannot be mapped back into them.

        Self-DM: one ``post_message`` (ungated, unaudited) — a bot→user DM
        is never an on-behalf post. When this self-DM is a
        DELIBERATE threaded reply (``thread_ts`` set — the ``notify post
        --thread-ts`` answer route), it retires the queued question that
        thread roots on: only this answer path deliberately threads
        under the question, so the retire fires iff the DM is genuinely an
        answer — an unrelated INFO DM that ``notify_user`` happens to thread
        under an open question never reaches here, and a DM Slack refused
        (``ok:false``, or no ``ts``) leaves the question pending for the next
        answerer pass rather than retiring an answer nobody received.
        Colleague/channel: gate
        first (raises :class:`OnBehalfPostBlockedError` on BLOCK with no
        recorded approval, before any wire call), post, then DM the
        after-receipt notice only on a successful publish (``ok`` truthy) —
        a colleague surface is never read aloud. Returns the raw Slack body
        so callers keep inspecting ``ok`` / ``error`` / ``ts``.
        """
        egress_location = EgressDestination(channel=channel, thread=thread_ts)
        with reporting_egress_errors(target, action, EgressKind.POST, destination=egress_location):
            if self._is_self_dm(channel):

                def publish_self_dm() -> RawAPIDict:
                    return self._messaging.post_message(
                        channel=channel, text=text, thread_ts=thread_ts, **blocks_kwarg(blocks)
                    )

                response = run_egress_transport(target, action, EgressKind.POST, publish_self_dm)
                if response.get("ok") and response.get("ts"):
                    _retire_threaded_answer(thread_ts)
                return report_egress(target, action, EgressKind.POST, response, destination=egress_location)
            routed = _route_colleague_send(
                _colleague_post(channel, text, action=action, target=target).with_blocks(blocks),
                exact=exact or bool(blocks),
            ).payload
            text = text if blocks else routed
            # One read: the post and its receipt name the same identity.
            route = {"as_bot": True} if as_bot else bot_route(action)
            try:
                response = require_on_behalf_approval(
                    target=target,
                    action=action,
                    context=context,
                    publish=lambda: _publish_or_rollback(
                        lambda: run_egress_transport(
                            target,
                            action,
                            EgressKind.POST,
                            lambda: self._post_routed(channel, text, thread_ts, route, blocks),
                        ),
                    ),
                )
            except _PublishDidNotLandError as unlanded:
                return report_egress(target, action, EgressKind.POST, unlanded.response, destination=egress_location)
            if response.get("ok") and receipt:
                notify_user_on_behalf_post(
                    post=PublishedPost(
                        target=target,
                        action=action,
                        destination=destination or channel,
                        artifact_url=channel,
                        summary=summary or text[:120],
                        message=landed_message(
                            self._messaging, channel=channel, ts=str(response.get("ts") or ""), thread_ts=thread_ts
                        ),
                    ),
                    actor=self._acting_identity(channel, route),
                )
            return report_egress(target, action, EgressKind.POST, response, destination=egress_location)

    def _post_routed(
        self, channel: str, text: str, thread_ts: str, route: dict[str, bool], blocks: list[RawAPIDict] | None
    ) -> RawAPIDict:
        as_bot = route.get("as_bot", False)
        if blocks:
            return self._messaging.post_routed(
                channel=channel, text=text, thread_ts=thread_ts, as_bot=as_bot, blocks=blocks
            )
        if as_bot:
            return self._messaging.post_routed(channel=channel, text=text, thread_ts=thread_ts, as_bot=True)
        return self._messaging.post_routed(channel=channel, text=text, thread_ts=thread_ts)

    def post_as_bot(self, *, channel: str, text: str, thread_ts: str, target: str, action: str) -> RawAPIDict:
        """The bot's own post, under *thread_ts* when given, on the bot token: it speaks for nobody, so no approval."""
        egress_location = EgressDestination(channel=channel, thread=thread_ts)
        with reporting_egress_errors(target, action, EgressKind.POST, destination=egress_location):
            response = run_egress_transport(
                target,
                action,
                EgressKind.POST,
                lambda: self._messaging.post_routed(channel=channel, text=text, thread_ts=thread_ts, as_bot=True),
            )
            return report_egress(target, action, EgressKind.POST, response, destination=egress_location)


def _posture_holds(action: str, context: OnBehalfContext | None) -> bool:
    """Whether the posture alone would hold this reaction for an approval (an authorship refusal is not lifted)."""
    return resolve_posture_verdict(action, context) is OnBehalfVerdict.BLOCK and not on_behalf_authorship_refusal(
        action, context
    )


def bot_route(action: str = "") -> dict[str, bool]:
    """The identity a colleague-surface wire call asks for; the posture and approval gates still decide whether.

    A chat bot pinned to its owner asks for review in the owner's own name; every other post is the bot's while their
    voice is held.
    """
    if action in _ASKED_IN_THE_OWNERS_NAME and slack_owner_dm_only_pinned():
        return {"as_bot": False}
    return {} if owner_voice_permitted() else {"as_bot": True}


def _colleague_post(channel: str, text: str, *, action: str, target: str) -> SendRequest:
    return SendRequest(
        channel=SendChannel.SLACK, destination=channel, payload=text, action=action, target=target, about=target
    )


def _route_colleague_send(request: SendRequest, *, exact: bool = False) -> SendVerdict:
    """Route a colleague-surface Slack send through the send-proxy.

    Returns the verdict: the possibly redacted payload to post and its audit row. Raises
    :class:`~teatree.core.send_proxy.SendBlockedError` when the destination is
    absent from the allowlist — a pre-wire block that composes with the
    on-behalf gate below it — or, with *exact*, when the proxy would change the text.
    """
    verdict = route_send(request)
    if not verdict.allowed:
        raise SendBlockedError.of(verdict)
    if exact and verdict.payload_redacted:
        reason = "the send-proxy would change the text, and this post must go out exactly as approved"
        raise SendBlockedError(replace(verdict, allowed=False, reason=reason))
    return verdict


def _retire_threaded_answer(thread_ts: str) -> None:
    """Retire the queued question a deliberate threaded self-DM answer replies to.

    Called only from the self-DM branch of :meth:`OnBehalfSlackEgress.post`,
    which is the ``notify post --thread-ts`` answer egress: the caller
    deliberately threads the reply under the question, so ``thread_ts`` here
    is a genuine "this DM answers that question" signal (unlike INFO/status DMs, which
    carry the most-recent active DM thread). The matching
    :class:`PendingChatInjection` row is stamped on BOTH columns in one CAS —
    ``loop_replied_at`` so the reactive cycle stops re-delegating a
    ``t3:answerer`` Task, and ``answered_at`` (the agent personally replied).
    Best-effort: a top-level self-DM (no ``thread_ts``) is a no-op and any DB
    failure is logged and swallowed so the DM is never lost.
    """
    if not thread_ts:
        return
    from teatree.core.models import PendingChatInjection

    try:
        PendingChatInjection.retire_answered_in_thread(thread_ts)
    except Exception as exc:  # noqa: BLE001 — retiring is a side path; never drop the DM
        logger.debug("retire-answered-question stamp failed for thread_ts=%s: %s", thread_ts, exc)


__all__ = [
    "CLI_NOTIFY_POST_ACTION",
    "NO_TOKEN_FOR_DESTINATION",
    "EgressAttempt",
    "EgressKind",
    "EgressOutcome",
    "OnBehalfPostBlockedError",
    "OnBehalfSlackEgress",
    "observe_on_behalf_egress",
    "observed_channel_post",
    "routed_channel_text",
    "suppress_on_behalf_egress",
]
