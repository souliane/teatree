"""Bot-to-operator Slack notification egress with explicit delivery outcomes."""

import logging
from collections.abc import Callable

from teatree.core.backend_factory import OwnerMessagingTransport, messaging_from_overlay
from teatree.core.backend_protocols import MessagingBackend
from teatree.core.egress_transport import EgressKind, suppressed_egress_response
from teatree.core.factory.report import ReportKind, report
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.notify_ledger import (
    already_sent_noop,
    claim_delivery_slot,
    finalize_failed,
    finalize_sent,
    maybe_stamp_answered,
    record_outbound_claim,
)
from teatree.core.notify_payload import format_notification, maybe_linkify, owner_question_payload
from teatree.core.notify_targets import (
    Addressee,
    label_fallback,
    resolve_ticket_addressee,
    resolve_user_channel,
    resolve_user_id,
)
from teatree.core.notify_types import (
    DEFAULT_NOTIFY_OPTIONS,
    NotifyKind,
    NotifyOptions,
    NotifyOutcome,
    NotifyReason,
    RefusedTextError,
    blocked,
)
from teatree.core.owner_dm.configured_channel import InChannel, delivered_or_to_the_user
from teatree.core.owner_dm.notify_routing import preflight_result, unrouted
from teatree.core.send_proxy import SendRequest, SendVerdict, route_send
from teatree.types import RawAPIDict
from teatree.utils.overlay_pin import overlay_pinned

logger = logging.getLogger(__name__)

#: Never reported here: never meant to leave, already left, another tick took it, or its refusal logged it once.
_NOT_REPORTED = frozenset(
    {
        NotifyReason.NONE,
        NotifyReason.INTERNAL_AUDIENCE,
        NotifyReason.ROUTED_TO_PULL,
        NotifyReason.ALREADY_SENT,
        NotifyReason.CLAIMED_BY_CONCURRENT_TICK,
        NotifyReason.REFUSED,
        NotifyReason.ON_THE_DASHBOARD,
    }
)


# ast-grep-ignore: ac-django-no-complexity-suppressions
def notify_user(  # noqa: PLR0913 — single notification egress; each kwarg is a documented opt-in / test override.
    text: str,
    *,
    kind: NotifyKind | str,
    idempotency_key: str,
    audience: NotifyAudience,
    backend: MessagingBackend | None = None,
    user_id: str | None = None,
    linkify: bool = True,
    answering_slack_ts: str = "",
    blocks: list[RawAPIDict] | None = None,
    factory_wide: bool = False,
) -> bool:
    """Whether the bot→user DM landed — the boolean face of :func:`notify_user_outcome`.

    Kept for the call sites that only branch on delivered-or-not. A caller that
    must report, retry, or escalate on a non-delivery calls
    :func:`notify_user_outcome` instead and reads its :class:`NotifyReason`.
    """
    return notify_user_outcome(
        text,
        kind=kind,
        idempotency_key=idempotency_key,
        audience=audience,
        options=NotifyOptions(
            backend=backend,
            user_id=user_id,
            linkify=linkify,
            answering_slack_ts=answering_slack_ts,
            blocks=blocks,
            factory_wide=factory_wide,
        ),
    ).sent


def notify_user_outcome(
    text: str,
    *,
    kind: NotifyKind | str,
    idempotency_key: str,
    audience: NotifyAudience,
    options: NotifyOptions = DEFAULT_NOTIFY_OPTIONS,
) -> NotifyOutcome:
    """Send a bot→user Slack DM and record an audit row; a non-delivery is reported once to the admins' surface.

    The one seam: every exit of :func:`_attempt` that did not deliver passes through here, so a card or alert nobody
    saw is one report (:mod:`teatree.core.factory.report`) and never a fallback to a private chat.
    """
    outcome = _attempt(text, kind=kind, idempotency_key=idempotency_key, audience=audience, options=options)
    _report_undelivered(outcome, options)
    return outcome


def _report_undelivered(outcome: NotifyOutcome, options: NotifyOptions) -> None:
    if outcome.sent or outcome.reason in _NOT_REPORTED:
        return
    if outcome.channel:
        report(ReportKind.ADMIN_CARD_UNDELIVERABLE, subject=outcome.channel)
    elif outcome.reason in {NotifyReason.NO_USER_ID, NotifyReason.NO_ADMIN_CHANNEL} and options.factory_wide:
        report(ReportKind.ADMIN_ALERT_UNROUTABLE)
    else:
        report(ReportKind.ADMIN_ALERT_UNDELIVERED, subject=f"dm:{outcome.reason.value}")


def _attempt(
    text: str,
    *,
    kind: NotifyKind | str,
    idempotency_key: str,
    audience: NotifyAudience,
    options: NotifyOptions,
) -> NotifyOutcome:
    kind_value = NotifyKind(kind) if not isinstance(kind, NotifyKind) else kind

    early = preflight_result(
        audience, idempotency_key, kind=kind_value, text=text, requested_push=options.requested_push
    ) or already_sent_noop(idempotency_key)
    if early is not None:
        return early

    resolved_backend, backend_refusal = (
        (options.backend, NotifyReason.NONE) if options.backend is not None else resolve_owner_dm_backend()
    )
    addressee = resolve_ticket_addressee(
        options.ticket_id,
        owner_id=options.user_id if options.user_id is not None else resolve_user_id(),
        question_id=options.question_id,
        factory_wide=options.factory_wide,
    )

    # Split, never conflated: the halves have different fixes, and a joint
    # message would hide which one failed. The backend half carries its own typed
    # refusal (none-at-all vs several-pick-one) from :func:`resolve_owner_dm_backend`.
    mentionable = addressee.user_id or (addressee.channel and audience is not NotifyAudience.ADMIN_QUESTION)
    if resolved_backend is None or not mentionable:
        reason = (
            backend_refusal
            if resolved_backend is None
            else NotifyReason.NO_ADMIN_CHANNEL
            if addressee.waits_for_channel
            else NotifyReason.NO_USER_ID
        )
        return unrouted(
            reason,
            idempotency_key,
            kind=kind_value,
            text=text,
            details=options.delivery_details(audience),
        )

    claim = claim_delivery_slot(
        idempotency_key, kind=kind_value.value, text=text, details=options.delivery_details(audience)
    )
    if isinstance(claim, NotifyOutcome):
        return claim

    outgoing_text = format_notification(maybe_linkify(text) if options.linkify else text, kind_value)
    outgoing_blocks = options.blocks
    outgoing_text, outgoing_blocks = label_fallback(outgoing_text, outgoing_blocks, addressee.fallback_requester)
    if audience is NotifyAudience.ADMIN_QUESTION:
        outgoing_text, outgoing_blocks = owner_question_payload(outgoing_text, outgoing_blocks, addressee.user_id)

    if proxy_gate := _operator_proxy_gate(outgoing_text, outgoing_blocks, claim, addressee):
        return proxy_gate

    from teatree.core.owner_dm.ticket_dm_delivery import record_ticket_thread_post_after_delivery

    delivery = _deliver_for_claim(claim, resolved_backend, addressee, options, (outgoing_text, outgoing_blocks))
    if isinstance(delivery, NotifyOutcome):
        return delivery
    channel, posted_ts = delivery
    if options.thread_ts:
        record_ticket_thread_post_after_delivery(
            channel=channel,
            thread_ts=options.thread_ts,
            posted_ts=posted_ts,
            idempotency_key=idempotency_key,
        )
    try:
        permalink = resolved_backend.get_permalink(channel=channel, ts=posted_ts)
    except Exception as exc:  # noqa: BLE001 — permalink lookup is best-effort
        logger.debug("notify_user permalink lookup failed for key=%s: %s", idempotency_key, exc)
        permalink = ""
    finalize_sent(
        claim_id=claim,
        channel=str(channel),
        posted_ts=posted_ts,
        permalink=permalink,
    )

    maybe_stamp_answered(
        idempotency_key=idempotency_key,
        answering_slack_ts=options.answering_slack_ts,
    )
    record_outbound_claim(
        idempotency_key=f"slack_dm:{idempotency_key}",
        target_url=permalink,
        channel=str(channel),
        posted_ts=posted_ts,
    )
    return NotifyOutcome(sent=True, channel=str(channel), ts=posted_ts, permalink=permalink)


def _deliver_for_claim(
    claim_id: int,
    backend: MessagingBackend,
    addressee: Addressee,
    options: NotifyOptions,
    payload: tuple[str, list[RawAPIDict] | None],
) -> tuple[str, str] | NotifyOutcome:
    try:
        channel, posted_ts, failure = _deliver(backend, addressee, options, payload)
    except RefusedTextError as refused:
        finalize_failed(claim_id=claim_id, error=refused)
        return blocked(NotifyReason.REFUSED, error=str(refused))
    if failure:
        logger.warning(
            "notify_user DID NOT DELIVER — owner NOT notified. claim=%s reason=%s: %s",
            claim_id,
            NotifyReason.DELIVERY_FAILED.value,
            failure,
        )
        finalize_failed(claim_id=claim_id, error=failure)
        return blocked(NotifyReason.DELIVERY_FAILED, error=failure, channel=addressee.channel)
    return channel, posted_ts


def resolve_owner_dm_backend() -> tuple[MessagingBackend | None, NotifyReason]:
    """Resolve the transport for a bot→owner DM: active overlay → sole credentialed → named refusal.

    The owner is a box-global target, so transport resolution mirrors the
    :func:`resolve_user_id` tier order instead of stopping at the active overlay:
    an active overlay that declares no transport (``messaging_backend = "noop"``)
    must not drop an owner DM that a sibling overlay's working credential can
    deliver. Tier one is the active/ambient :func:`messaging_from_overlay`
    resolution with its truthy noop backend REJECTED (via the ``is_noop``
    capability marker — ``core`` cannot import the concrete class) —
    handing the noop to the delivery path drops the DM behind a misleading
    Slack-shaped error ("open_dm returned an empty channel"). Tier two falls
    back to the sole registered overlay carrying real credentials
    (:meth:`OwnerMessagingTransport.credentialed_backends` — credentials, not count).

    A refusal names itself so the caller can act on it:
    :attr:`NotifyReason.NO_MESSAGING_BACKEND` when no overlay has a transport,
    :attr:`NotifyReason.AMBIGUOUS_OVERLAY` when several do and none is the
    active one — two different fixes, never conflated. The returned backend is
    never a noop.

    Resolution rides overlay discovery (``ep.load()`` imports overlay modules),
    so a broken entry point can raise arbitrary errors here; the egress's
    never-raise contract turns that into a WARN plus the named
    no-transport refusal — the DM parks as a recoverable NOOP row instead of
    the crash killing the CLI turn.
    """
    try:
        active = messaging_from_overlay()
        # The marker is read off the TYPE: it is a ClassVar on the noop backend,
        # and an instance-level getattr would misread a MagicMock stub's truthy
        # auto-attribute as "noop" and drop a deliverable DM.
        if active is not None and not getattr(type(active), "is_noop", False):
            return active, NotifyReason.NONE
        credentialed = OwnerMessagingTransport.credentialed_backends()
    except Exception:
        logger.warning("owner-DM transport resolution failed — treating as no transport", exc_info=True)
        return None, NotifyReason.NO_MESSAGING_BACKEND
    if len(credentialed) == 1:
        return credentialed[0], NotifyReason.NONE
    if credentialed:
        return None, NotifyReason.AMBIGUOUS_OVERLAY
    return None, NotifyReason.NO_MESSAGING_BACKEND


def post_dm_message(
    backend: MessagingBackend, *, channel: str, text: str, thread_ts: str, blocks: list[RawAPIDict] | None = None
) -> RawAPIDict:
    """The one wire call of an owner DM; ``blocks`` is passed only with a table, so an older backend works."""
    if blocks is None:
        return backend.post_message(channel=channel, text=text, thread_ts=thread_ts)
    return backend.post_message(channel=channel, text=text, thread_ts=thread_ts, blocks=blocks)


def _deliver_dm(
    backend: MessagingBackend,
    *,
    user_id: str,
    text: str,
    blocks: list[RawAPIDict] | None = None,
    thread_ts: str | Callable[[str], str] | None = None,
) -> tuple[str, str, str]:
    sent = _post_to_dm(backend, user_id=user_id, text=text, blocks=blocks, thread_ts=thread_ts)
    return delivered_or_to_the_user(
        sent, backend, user_id, lambda direct: _post_to_dm(direct, user_id=user_id, text=text, blocks=blocks)
    )


def _post_to_dm(
    backend: MessagingBackend,
    *,
    user_id: str,
    text: str,
    blocks: list[RawAPIDict] | None = None,
    thread_ts: str | Callable[[str], str] | None = None,
) -> tuple[str, str, str]:
    """Open a DM and post ``text``, returning ``(channel, ts, failure)``.

    ``thread_ts`` names an explicit thread, or a callback that resolves a
    ticket thread after the DM channel opens. Empty posts at the DM root.

    ``failure`` is ``""`` on a confirmed delivery (non-empty channel,
    ``ok:true`` response with a non-empty ``ts``). Otherwise it holds a
    human-readable reason and ``(channel, ts)`` must NOT be trusted —
    every non-empty ``failure`` is a HARD FAILURE for the caller.

    The three non-delivery shapes Slack produces are:
    (a) ``open_dm`` returns ``""`` — ``conversations.open ok:false``
    (missing scope, user not found); posting to ``""`` silently no-ops.
    (b) ``post_message`` raises — transport/network error.
    (c) ``post_message`` returns ``ok:false`` (missing_scope,
    channel_not_found) or ``ok:true`` with no ``ts`` — nothing landed.

    The text goes out through ``backend.post_message`` (``chat.postMessage``),
    which always returns ``{"ok": true, "ts": "…"}``.
    """
    # A preview (`loops_tick --loop followup --dry-run`) installs a suppressor and must
    # not DM the owner either — a run that "posts nothing" still pinging them is a lie. The
    # action name pairs with `teatree.loop.followup_dry_run._OWNER_DM_ACTION`, which classes
    # it owner-facing so it never counts as an authorship breach. Inert with no suppressor.
    suppressed = suppressed_egress_response(user_id, "owner_dm_post", EgressKind.POST)
    if suppressed is not None:
        return "dry-run", str(suppressed.get("ts") or "dry-run"), ""
    channel = ""
    try:
        channel = backend.open_dm(user_id)
        if not channel:
            return "", "", "open_dm returned an empty channel (Slack conversations.open ok:false)"
        if isinstance(thread_ts, str):
            thread = thread_ts
        elif thread_ts is None:
            thread = ""
        else:
            thread = thread_ts(channel)
        response = post_dm_message(backend, channel=channel, text=text, thread_ts=thread, blocks=blocks)
    except RefusedTextError:
        raise
    except Exception as exc:  # noqa: BLE001 — notify must never bubble up
        return channel, "", str(exc)

    posted_ts = str(response.get("ts", "")) if isinstance(response, dict) else ""
    response_ok = bool(response.get("ok")) if isinstance(response, dict) else False
    if not response_ok or not posted_ts:
        slack_error = str(response.get("error", "")) if isinstance(response, dict) else ""
        detail = f"Slack post failed: {slack_error}" if slack_error else "Slack post returned no message ts"
        return channel, posted_ts, detail

    return channel, posted_ts, ""


def _deliver(
    backend: MessagingBackend,
    addressee: Addressee,
    options: NotifyOptions,
    message: tuple[str, list[RawAPIDict] | None],
) -> tuple[str, str, str]:
    """Post *message* to *addressee*: in the card channel, in a ticket's thread, or in the private chat."""
    from teatree.core.owner_dm.ticket_dm_delivery import TicketDmRequest, deliver_ticket_dm

    text, blocks = message
    if options.ticket_id is not None and not options.thread_ts and not addressee.channel:
        return deliver_ticket_dm(
            TicketDmRequest(
                backend=backend,
                addressee=addressee,
                text=text,
                blocks=blocks,
                ticket_id=options.ticket_id,
                deliver=_deliver_dm,
                question_id=options.question_id,
                fallback_thread_ts=options.fallback_thread_ts,
            )
        )
    if not addressee.channel:
        return _deliver_dm(backend, user_id=addressee.user_id, text=text, blocks=blocks, thread_ts=options.thread_ts)
    in_channel = InChannel(backend, addressee.channel)
    thread_ts = options.thread_ts or options.fallback_thread_ts
    return _deliver_dm(in_channel, user_id=addressee.user_id, text=text, blocks=blocks, thread_ts=thread_ts)


def _operator_proxy_gate(
    text: str, blocks: list[RawAPIDict] | None, claim_id: int | None, addressee: Addressee
) -> NotifyOutcome | None:
    """Refuse an operator DM the send proxy would alter; with no *claim_id* the caller finalizes its own row."""
    if (error := _operator_proxy_refusal(text, blocks, addressee)) is None:
        return None
    if claim_id is not None:
        finalize_failed(claim_id=claim_id, error=error)
    return blocked(NotifyReason.DELIVERY_FAILED, error=error, channel=addressee.channel)


def _operator_proxy_refusal(text: str, blocks: list[RawAPIDict] | None, addressee: Addressee) -> str | None:
    verdict = _route_through_send_proxy(SendRequest.notice(text, blocks, addressee))
    if addressee.is_owner or (
        verdict is not None and verdict.allowed and not verdict.payload_redacted and not verdict.redaction_failed
    ):
        return None
    if verdict is not None and verdict.payload_redacted:
        return "send-proxy redacted an operator DM"
    return verdict.reason if verdict is not None else "send-proxy unavailable"


def _route_through_send_proxy(request: SendRequest) -> SendVerdict | None:
    try:
        return route_send(request)
    except Exception as exc:  # noqa: BLE001 — send-proxy audit is a side path; never break notify.
        logger.debug("notify_user send-proxy audit failed: %s", exc)


def drain_undelivered_notifies(
    *, user_id: str = "", overlay: str = "", backend: MessagingBackend | None = None, limit: int = 50
) -> tuple[int, int]:
    """Re-deliver INFO DMs that stranded with no reachable backend.

    The cross-tick re-delivery peer of the
    :mod:`teatree.core.notify_question_drains` QUESTION drains. A
    bot→user INFO DM fired from a sub-agent shell whose restricted PATH
    cannot read ``pass`` resolves no messaging backend, so :func:`notify_user`
    records a recoverable NOOP :class:`BotPing` row and returns ``False`` — the
    DM is durably parked, not lost. This drain runs on a later tick in a
    context that *does* have a working backend (the orchestrator loop) and
    re-attempts each parked INFO row under its original ``idempotency_key``.

    Bounded so it can never grind forever. Before attempting any delivery the drain
    :meth:`BotPing.expire_stale_info` terminally EXPIRES rows past
    :attr:`BotPing.REDELIVERY_AGE_CUTOFF` (stale operator noise that must never surface
    late) or past :attr:`BotPing.MAX_REDELIVERY_ATTEMPTS` (the per-row attempt cap). For
    each remaining recoverable row it re-runs :func:`notify_user`; a row that did NOT
    deliver (no backend resolved in this context) has its :attr:`BotPing.attempts`
    bumped so it converges on the cap instead of re-recording the same NOOP under its
    unique key every tick.

    Distinct from the :func:`teatree.messaging.notify_with_fallback` NOOP rule
    ("a NOOP is not recoverable"): that wrapper retries the *same* call within
    one turn over the *same* unconfigured backend, where a NOOP genuinely
    cannot recover. This drain retries on a *different tick* in a *different*
    context whose backend resolves — the only place a NOOP becomes deliverable.

    Re-delivery is via :func:`notify_user` under the parked key, so
    :meth:`BotPing.claim_delivery` replaces the recoverable row with a fresh
    claim and the existing idempotency/audit invariants hold unchanged. Fails
    open: one row's delivery failure (re-recorded on its own row) never aborts
    the drain or raises. Returns ``(delivered, total)`` over the rows attempted.
    """
    from teatree.core.models import BotPing

    BotPing.expire_stale_info()

    rows = list(BotPing.recoverable_info(limit=limit))
    if not rows:
        return 0, 0

    delivered = 0
    with overlay_pinned(overlay):
        for row in rows:
            # ``recoverable_info`` only returns owner-audience rows, so the
            # stored audience is always one the owner reads — redeclare it so
            # the re-delivery does not fall foul of the deny-by-default gate.
            if notify_user(
                row.text,
                kind=NotifyKind.INFO,
                idempotency_key=row.idempotency_key,
                audience=NotifyAudience(row.audience),
                backend=backend,
                user_id=user_id or None,
                factory_wide=row.factory_wide,
            ):
                delivered += 1
            else:
                BotPing.bump_attempt(row.idempotency_key)

    BotPing.expire_stale_info()

    return delivered, len(rows)


__all__ = [
    "NotifyKind",
    "NotifyOptions",
    "NotifyOutcome",
    "NotifyReason",
    "drain_undelivered_notifies",
    "notify_user",
    "notify_user_outcome",
    "resolve_owner_dm_backend",
    "resolve_user_channel",
    "resolve_user_id",
]
