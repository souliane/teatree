"""Reply transport — the outbound half of the autonomous-events loop.

Every place teatree posts on behalf of the user (Slack thread reply,
Slack DM, GitLab MR note, GitHub pull request comment) goes through a
``Replier`` so the audit trail in ``ReplyDispatch`` is canonical and
idempotency keys are enforced.

`_BaseReplier` owns the shared contract: build a `ReplySpec`, short
out on a duplicate idempotency key, call the subclass `_deliver` hook,
and record the outcome (`sent` on success, `failed` + `error_message`
on any exception). Subclasses implement exactly one method —
`_deliver` — which performs the platform API call and raises on
failure. `NoopReplier` (the default for dev/tests and the fallback when
no backend is configured) delivers nothing and records `sent`. The
`replier_for` factory picks the production subclass for an
`IncomingEvent.source`, falling back to `NoopReplier` when the matching
backend was not injected (the loop scanner stays functional; wiring
real per-overlay backends is tracked separately).
"""

import logging
from contextlib import nullcontext
from dataclasses import dataclass
from typing import TYPE_CHECKING, ClassVar, Protocol

from django.db import IntegrityError, transaction

from teatree.core.gates.privacy_gate import PrivacyGateResult, scan_outbound_text
from teatree.core.models import IncomingEvent, ReplyDispatch
from teatree.core.on_behalf_gate_recorded import OnBehalfPostBlockedError, require_on_behalf_approval
from teatree.core.on_behalf_post_receipt import PublishedPost, landed_message, notify_user_on_behalf_post
from teatree.core.publishing.reply_forge_clients import GitHubCommentClient, GitLabNoteClient
from teatree.core.publishing.slack_reply_text import linkify_for_slack
from teatree.core.send_proxy import SendBlockedError, SendChannel, SendRequest, normalized_forge_repo, route_send
from teatree.slack_mrkdwn import normalize_slack_message

if TYPE_CHECKING:
    from teatree.core.backend_protocols import MessagingBackend

logger = logging.getLogger(__name__)


class PublicationPrivacyBlockedError(RuntimeError):
    """A reply body tripped the publication privacy gate — it must NOT egress.

    Raised on the on-behalf delivery path so a finding fails CLOSED: in
    :meth:`_BaseReplier._send` it is caught and converted to a FAILED
    ``ReplyDispatch``, and on the :meth:`_BaseReplier.redeliver` retry path it
    propagates to the sweep, which keeps the row FAILED until the body is
    redacted. Builds its own message from the gate result (mirroring
    ``OnBehalfPostBlockedError``).
    """

    def __init__(self, result: PrivacyGateResult) -> None:
        names = ", ".join(sorted({match.pattern_name for match in result.matches}))
        super().__init__(
            f"publication privacy gate refused: {result.target_repo} is public and the body "
            f"trips {len(result.matches)} privacy pattern(s) ({names}); redact before posting."
        )


@dataclass(slots=True)
class ReplySpec:
    event: IncomingEvent
    target_ref: str
    body: str
    idempotency_key: str
    action_name: str


class Replier(Protocol):
    def post_in_thread(
        self,
        *,
        event: IncomingEvent,
        target_ref: str,
        thread_ref: str,
        body: str,
        idempotency_key: str,
    ) -> ReplyDispatch: ...

    def post_dm(
        self,
        *,
        event: IncomingEvent,
        actor: str,
        body: str,
        idempotency_key: str,
    ) -> ReplyDispatch: ...

    def post_comment(
        self,
        *,
        event: IncomingEvent,
        target_ref: str,
        body: str,
        idempotency_key: str,
    ) -> ReplyDispatch: ...

    def redeliver(self, dispatch: ReplyDispatch) -> None: ...


#: Code-host sources (``channel_ref`` is a repo slug) → the visibility probe's forge.
#: A Slack/CI source has no repo target, so it is absent and scoped OUT of the gate.
_FORGE_BY_SOURCE: dict[str, str] = {
    IncomingEvent.Source.GITHUB: "github",
    IncomingEvent.Source.GITLAB: "gitlab",
}


#: The outbound surface each reply source posts to — routes the send-proxy audit.
_SEND_CHANNEL_BY_SOURCE: dict[str, SendChannel] = {
    IncomingEvent.Source.SLACK: SendChannel.SLACK,
    IncomingEvent.Source.GITHUB: SendChannel.GITHUB,
    IncomingEvent.Source.GITLAB: SendChannel.GITLAB,
}


def _route_reply(spec: ReplySpec) -> str:
    """Route an on-behalf reply body through the send-proxy.

    Returns the body to deliver (with matching terms redacted) and raises
    :class:`SendBlockedError` when the proxy refuses the destination. It records
    one :class:`~teatree.core.models.send_audit.SendAudit` row per reply.
    """
    channel = _SEND_CHANNEL_BY_SOURCE.get(spec.event.source, SendChannel.OTHER)
    about = destination = spec.event.channel_ref
    if channel in {SendChannel.GITHUB, SendChannel.GITLAB}:
        destination = f"{channel.value}:{normalized_forge_repo(destination)}"
    verdict = route_send(
        SendRequest(
            channel=channel,
            destination=destination,
            payload=spec.body,
            action=spec.action_name,
            target=spec.target_ref,
            about=about,
        ),
    )
    if not verdict.allowed:
        raise SendBlockedError.of(verdict)
    return verdict.payload


def _enforce_privacy(spec: ReplySpec) -> None:
    """Raise :class:`PublicationPrivacyBlockedError` if *spec.body* trips the gate.

    The send-time chokepoint for the gate on the colleague code-host
    surfaces: a GitLab MR note carries the body to a repo
    that may be PUBLIC, so it is scanned for the overlay's redact-terms plus the
    built-in quote anchors before the wire call. Scoped to code-host events only
    (:data:`_FORGE_BY_SOURCE`) — a Slack thread reply carries a channel ref, not
    a repo slug, so it is out of scope here (and never mis-classified as a public
    repo). :func:`scan_outbound_text` then derives public-ness from the visibility
    axis, so a provably-private repo is a clean pass. Shared by ``_send`` (caught
    → FAILED) and ``redeliver`` (propagates to the retry sweep).
    """
    forge = _FORGE_BY_SOURCE.get(spec.event.source)
    if forge is None:
        return
    result = scan_outbound_text(text=spec.body, target_repo=spec.event.channel_ref, forge=forge)
    if result.refused:
        raise PublicationPrivacyBlockedError(result)


class _BaseReplier:
    """Shared post_* dispatch, idempotency, and outcome recording.

    Subclasses override only :meth:`_deliver`. It performs the platform
    API call and raises on failure; the base records ``sent``/``failed``.
    """

    #: Actions that post under the user's identity to a colleague/customer
    #: surface — gated by the active posture (BLOCK under a forbidding one).
    #: ``post_dm`` is a bot→user message and is
    #: intentionally absent (never gated).
    _ON_BEHALF_ACTIONS: ClassVar[frozenset[str]] = frozenset({"post_in_thread", "post_comment"})

    def post_in_thread(
        self,
        *,
        event: IncomingEvent,
        target_ref: str,
        thread_ref: str,
        body: str,
        idempotency_key: str,
    ) -> ReplyDispatch:
        composite_target = f"{target_ref}/{thread_ref}" if thread_ref else target_ref
        return self._send(
            ReplySpec(
                event=event,
                target_ref=composite_target,
                body=body,
                idempotency_key=idempotency_key,
                action_name="post_in_thread",
            ),
        )

    def post_dm(
        self,
        *,
        event: IncomingEvent,
        actor: str,
        body: str,
        idempotency_key: str,
    ) -> ReplyDispatch:
        return self._send(
            ReplySpec(
                event=event,
                target_ref=actor,
                body=body,
                idempotency_key=idempotency_key,
                action_name="post_dm",
            ),
        )

    def post_comment(
        self,
        *,
        event: IncomingEvent,
        target_ref: str,
        body: str,
        idempotency_key: str,
    ) -> ReplyDispatch:
        return self._send(
            ReplySpec(
                event=event,
                target_ref=target_ref,
                body=body,
                idempotency_key=idempotency_key,
                action_name="post_comment",
            ),
        )

    def _send(self, spec: ReplySpec) -> ReplyDispatch:
        # Idempotency is intrinsic to the ReplyDispatch *record*: the
        # idempotency key is atomically reserved with a PENDING row
        # *before* the side effect, so a second caller racing on the same
        # key (including a non-loop / cron caller without the machine-wide
        # `loops_tick` flock) reuses the reserved row and never
        # re-delivers. The IntegrityError recovery below remains as
        # defense-in-depth for the create-vs-create race.
        try:
            with transaction.atomic():
                dispatch, created = ReplyDispatch.objects.get_or_create(
                    idempotency_key=spec.idempotency_key,
                    defaults={
                        "event": spec.event,
                        "target_ref": spec.target_ref,
                        "action_name": spec.action_name,
                        "status": ReplyDispatch.Status.PENDING,
                        "body": spec.body,
                    },
                )
        except IntegrityError:
            logger.debug("Reply %s already recorded — idempotent no-op", spec.idempotency_key)
            return ReplyDispatch.objects.get(idempotency_key=spec.idempotency_key)
        if not created:
            logger.debug("Reply %s already recorded — idempotent no-op", spec.idempotency_key)
            return dispatch
        if spec.action_name in self._ON_BEHALF_ACTIONS:
            try:
                _enforce_privacy(spec)
                # The send-proxy audits the reply, redacts the body, and
                # refuses a non-allowlisted destination before any wire call.
                spec.body = _route_reply(spec)
                # Consume + deliver + audit run in one transaction.atomic
                # inside the gate, so a delivery failure rolls back the consume
                # (the approval is never burned) and no audit lies. A BLOCK with
                # no recorded approval raises before any wire call.
                posted_ref = require_on_behalf_approval(
                    target=spec.target_ref,
                    action=spec.action_name,
                    publish=lambda: self._deliver(spec),
                )
            except (SendBlockedError, OnBehalfPostBlockedError) as blocked:
                # Surface, never silently drop and never post unattended: the
                # FAILED row + actionable message is the user-notify path. For an
                # on-behalf block the retry sweep re-attempts once a user records
                # the OnBehalfApproval (no TTY) and the gate then passes; for a
                # send-proxy allowlist block it stays FAILED until the operator
                # seeds the destination or the mode returns to warn.
                logger.warning("Reply %s blocked before the wire call: %s", spec.idempotency_key, blocked)
                return self._finalize(
                    dispatch,
                    status=ReplyDispatch.Status.FAILED,
                    error_message=str(blocked),
                )
            except Exception as exc:  # noqa: BLE001 — any backend failure becomes a FAILED row
                logger.warning("Reply %s delivery failed: %s", spec.idempotency_key, exc)
                return self._finalize(dispatch, status=ReplyDispatch.Status.FAILED, error_message=str(exc))
        else:
            try:
                # Savepoint so a DB-level error raised inside subclass
                # `_deliver` (e.g. a create-vs-create race) does not poison
                # the outer transaction and the FAILED finalize can still run.
                # Only inside one: at top level atomic() would hold a transaction open across the wire call.
                with transaction.atomic() if transaction.get_connection().in_atomic_block else nullcontext():
                    posted_ref = self._deliver(spec)
            except Exception as exc:  # noqa: BLE001 — any backend failure becomes a FAILED row
                logger.warning("Reply %s delivery failed: %s", spec.idempotency_key, exc)
                return self._finalize(dispatch, status=ReplyDispatch.Status.FAILED, error_message=str(exc))
        if spec.action_name in self._ON_BEHALF_ACTIONS:
            # After-receipt visibility DM. Fires only for the same
            # colleague-visible actions the pre-gate scopes (post_dm /
            # internal writes excluded). Never raises, never rolls back —
            # the SENT finalize below is unreachable until it returns.
            notify_user_on_behalf_post(
                post=PublishedPost(
                    target=spec.target_ref,
                    action=spec.action_name,
                    destination=spec.target_ref,
                    artifact_url=posted_ref or spec.target_ref,
                    summary=spec.body,
                ),
                actor="owner",
            )
        return self._finalize(dispatch, status=ReplyDispatch.Status.SENT)

    @staticmethod
    def _finalize(
        dispatch: ReplyDispatch,
        *,
        status: ReplyDispatch.Status,
        error_message: str = "",
    ) -> ReplyDispatch:
        dispatch.status = status
        dispatch.error_message = error_message
        with transaction.atomic():
            dispatch.save(update_fields=["status", "error_message"])
        return dispatch

    def redeliver(self, dispatch: ReplyDispatch) -> None:
        """Re-attempt a previously-recorded dispatch (the retry-sweep path).

        Rebuilds the ``ReplySpec`` from the persisted row and calls
        ``_deliver``. Raises on failure. Does NOT touch the row — the
        sweep owns the status/retry bookkeeping so the idempotency
        short-circuit in ``_send`` (which would just return the existing
        FAILED row) is bypassed. The on-behalf gate is re-checked here so a
        retry never bypasses it: if still blocked, :class:`OnBehalfPostBlockedError`
        propagates and the sweep keeps the row FAILED until the user records
        an approval.

        The consume + deliver + audit run in one ``transaction.atomic``
        inside the gate, so a redeliver that fails rolls back the consume —
        the recorded approval is REUSED across redelivers instead of a fresh
        approval being burned on every retry.
        """
        spec = ReplySpec(
            event=dispatch.event,
            target_ref=dispatch.target_ref,
            body=dispatch.body,
            idempotency_key=dispatch.idempotency_key,
            action_name=dispatch.action_name,
        )
        if dispatch.action_name in self._ON_BEHALF_ACTIONS:
            # Re-scan on retry: a leaking (or newly-matched) body stays FAILED, never egresses.
            _enforce_privacy(spec)
            # Re-route on retry too — an enforce-mode allowlist block or
            # redaction is re-applied, never bypassed by the redeliver path.
            spec.body = _route_reply(spec)
            posted_ref = require_on_behalf_approval(
                target=dispatch.target_ref,
                action=dispatch.action_name,
                publish=lambda: self._deliver(spec),
            )
        else:
            posted_ref = self._deliver(spec)
        if dispatch.action_name in self._ON_BEHALF_ACTIONS:
            notify_user_on_behalf_post(
                post=PublishedPost(
                    target=dispatch.target_ref,
                    action=dispatch.action_name,
                    destination=dispatch.target_ref,
                    artifact_url=posted_ref or dispatch.target_ref,
                    summary=dispatch.body,
                ),
                actor="owner",
            )

    def _deliver(self, spec: ReplySpec) -> str:
        """Perform the platform post; return the posted artifact URL/ref.

        Returns ``""`` when the subclass cannot cheaply derive a URL —
        the caller falls back to ``spec.target_ref`` for the
        after-receipt DM. Raises on delivery failure (the base records
        a FAILED dispatch).
        """
        raise NotImplementedError


class NoopReplier(_BaseReplier):
    """Records the dispatch as ``sent`` without any network I/O.

    Default for dev/tests and the fallback when ``replier_for`` has no
    backend for the event's source.
    """

    def _deliver(self, spec: ReplySpec) -> str:
        logger.debug("%s swallowing %d-char body for %s", type(self).__name__, len(spec.body), spec.target_ref)
        return ""


class SlackReplier(_BaseReplier):
    """Posts via the Slack Web API (``SlackBotBackend``)."""

    def __init__(self, *, bot: "MessagingBackend") -> None:
        self._bot = bot

    def _deliver(self, spec: ReplySpec) -> str:
        # post_dm carries the recipient in spec.target_ref (the explicit
        # `actor` arg), which may differ from event.actor — e.g. escalating
        # to a lead. Thread/comment replies always go back to the
        # originating event's channel/thread; the spec's target_ref there
        # is the composite recorded for audit, not a routing override.
        normalized = normalize_slack_message(linkify_for_slack(spec.body))
        if spec.action_name == "post_dm":
            channel = self._bot.open_dm(spec.target_ref)
            if not channel:
                msg = f"could not open DM with {spec.target_ref}"
                raise RuntimeError(msg)
            self._bot.post_message(channel=channel, text=normalized, thread_ts="")
            return ""
        channel = spec.event.channel_ref
        response = self._bot.post_message(channel=channel, text=normalized, thread_ts=spec.event.thread_ref)
        posted = landed_message(
            self._bot, channel=channel, ts=str(response.get("ts", "")), thread_ts=spec.event.thread_ref
        )
        return posted.link or f"slack://channel?id={channel}"


class GitLabReplier(_BaseReplier):
    """Posts an MR note via the GitLab REST API."""

    def __init__(self, *, client: GitLabNoteClient) -> None:
        self._client = client

    def _deliver(self, spec: ReplySpec) -> str:
        project = self._client.resolve_project(spec.event.channel_ref)
        if project is None:
            msg = f"could not resolve GitLab project {spec.event.channel_ref}"
            raise RuntimeError(msg)
        raw_iid = spec.event.thread_ref.strip()
        if not raw_iid.isdigit():
            msg = f"GitLab MR iid is not numeric: {spec.event.thread_ref!r}"
            raise RuntimeError(msg)
        result = self._client.post_json(
            f"projects/{project.project_id}/merge_requests/{int(raw_iid)}/notes",
            {"body": spec.body},
        )
        if isinstance(result, dict):
            web_url = result.get("web_url") or result.get("html_url")
            if web_url:
                return str(web_url)
        # No note URL in the response → the canonical MR ref still names
        # where the note landed.
        return f"{spec.event.channel_ref}!{int(raw_iid)}"


class GitHubReplier(_BaseReplier):
    """Posts a pull request comment through the GitHub host, whose write the write route table admits."""

    def __init__(self, *, client: GitHubCommentClient) -> None:
        self._client = client

    def _deliver(self, spec: ReplySpec) -> str:
        number = spec.event.thread_ref.strip()
        if not number.isdigit():
            msg = f"GitHub pull request number is not numeric: {spec.event.thread_ref!r}"
            raise RuntimeError(msg)
        result = self._client.post_pr_comment(repo=spec.event.channel_ref, pr_iid=int(number), body=spec.body)
        return str(result.get("html_url") or f"{spec.event.channel_ref}#{int(number)}")


def replier_for(
    source: str,
    *,
    bot: "MessagingBackend | None" = None,
    gitlab: GitLabNoteClient | None = None,
    github: GitHubCommentClient | None = None,
) -> Replier:
    """Pick the production replier for *source*, or ``NoopReplier``.

    The matching backend must be injected; when it is absent the loop
    scanner still functions (records the dispatch) but performs no
    network I/O. Wiring real per-overlay backends is tracked in a
    follow-up — the source alone does not identify the overlay.
    """
    if source == IncomingEvent.Source.SLACK and bot is not None:
        return SlackReplier(bot=bot)
    if source == IncomingEvent.Source.GITLAB and gitlab is not None:
        return GitLabReplier(client=gitlab)
    if source == IncomingEvent.Source.GITHUB and github is not None:
        return GitHubReplier(client=github)
    return NoopReplier()
