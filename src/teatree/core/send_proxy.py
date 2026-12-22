"""The single outbound chokepoint every artifact routes through.

One send-proxy owns three concerns for every outbound artifact — a Slack
post/DM/react (:mod:`teatree.core.notify`, :class:`~teatree.core.on_behalf_egress.OnBehalfSlackEgress`,
:mod:`teatree.core.reply_transport`) and a forge PR/MR/issue comment
(:class:`teatree.cli.review.service.ReviewService`, the issue-filing path):

1.  **It is the ONLY module that reads a posting credential.** Every
    point-of-use secret-store read for a Slack bot/app/user token or a
    GitHub/GitLab forge token goes through :func:`read_posting_credential`,
    so the credential surface is one auditable function instead of scattered
    ``read_pass`` calls. (Pinned by the single-credential-reader grep-gate.)

2.  **It enforces a per-overlay destination allowlist** (Slack channels and
    forge repos). A non-allowlisted destination is refused before delivery.

3.  **It runs redaction on every payload.** Matching overlay redact terms are
    redacted before the wire call.

Every send writes one :class:`~teatree.core.models.send_audit.SendAudit` row
carrying the delegation provenance. The audit write is
best-effort and cannot break a send.

Home is :mod:`teatree.core`: it imports config and the overlay loader (for the
allowlist + redact terms) — no edge into ``teatree.backends``. The ``SendAudit`` / ``Provenance``
model imports are DEFERRED into the functions that use them: this module sits on
the CLI bootstrap path (``teatree.cli.review.service`` imports it at module
scope, reached from ``teatree.cli`` before ``django.setup()``), so a top-level
``teatree.core.models.*`` import would drag the whole model registry in
pre-app-registry and raise ``ImproperlyConfigured``.
"""

import logging
import re
from dataclasses import dataclass, field, replace
from enum import StrEnum
from fnmatch import fnmatch
from typing import TYPE_CHECKING

from django.db import DatabaseError, transaction

from teatree.config import get_effective_settings
from teatree.config.closed_projects import project_is_closed
from teatree.core.gates.privacy_gate import PrivacyGateResult, format_refusal, overlay_privacy_rules, scan_outbound_text
from teatree.core.modelkit.gate_registry import RULE_DECIDED, get_resolver
from teatree.core.modelkit.task_failure_taxonomy import COMMENT_CHECK_PREFIX, HELD_FOR_THE_OWNER
from teatree.core.notify_targets import Addressee
from teatree.core.operator_auth.registered_slack_people import registered_operator_slack_ids
from teatree.core.overlays.forge_write_hook import forge_write_hook
from teatree.core.publishing.owner_words import owner_words_verdict, paraphrase_instruction
from teatree.core.publishing.slack_blocks import scanned_text, transmitted_strings
from teatree.core.review.outbound_wording import chat_text_refusal, outbound_text_refusal, secret_refusal
from teatree.core.session_identity import current_session_id
from teatree.hooks import verbatim_paste
from teatree.types import RawAPIDict
from teatree.utils import secrets
from teatree.utils.forge import FORGES
from teatree.utils.overlay_pin import pinned_overlay_name

if TYPE_CHECKING:
    # Annotation-only: keeps ``_audit_verdict``'s return type resolvable to the
    # ORM model without a runtime import on the pre-app-registry bootstrap path.
    from teatree.core.models.send_audit import SendAudit

logger = logging.getLogger(__name__)

#: Placeholder a redacted whole-token match is replaced with.
REDACTION_PLACEHOLDER = "[redacted]"

#: Destination prefix of the audit-only rows that hold a private issue judgment.
PRIVATE_JUDGMENT_DESTINATION_PREFIX = "private-judgment:"
NOTION_DESTINATION_PREFIX = "notion:"

#: How much of the payload is kept in the audit row's non-sensitive preview.
_PAYLOAD_SUMMARY_CHARS = 200


def read_posting_credential(ref: str) -> str:
    """Read a *posting* credential (Slack/forge token) from the secret store.

    THE single point-of-use reader for every posting credential — the Slack
    bot/app/user token and the GitHub/GitLab forge token. Consolidating the
    reads here (instead of scattered ``read_pass`` call sites) makes the
    credential surface one auditable function; the single-credential-reader
    grep-gate pins that no other module reads a posting credential directly.

    A blank *ref* short-circuits to ``""`` (no store call).

    The underlying :func:`teatree.utils.secrets.read_pass` is reached through
    the module (``secrets.read_pass``), not a bound import, so
    ``patch("teatree.utils.secrets.read_pass", …)`` stays the one stub point for
    the whole posting-credential path.
    """
    if not ref:
        return ""
    return secrets.read_pass(ref)


class SendChannel(StrEnum):
    """The outbound surface a send targets — routes the audit + visibility probe."""

    SLACK = "slack"
    GITHUB = "github"
    GITLAB = "gitlab"
    OTHER = "other"


def _default_provenance() -> str:
    """The default ``SendRequest.provenance`` — ``Provenance.OWNER`` (the operator's own send).

    A ``default_factory`` (not a class-body constant) so the ``Provenance``
    import stays deferred: the enum lives in the ``teatree.core.models`` package,
    whose ``__init__`` eagerly loads the ORM model registry, and evaluating it at
    class-definition time would break the pre-app-registry CLI bootstrap path.
    """
    from teatree.core.models.provenance import Provenance

    return Provenance.OWNER.value


@dataclass(frozen=True, slots=True)
class SendRequest:
    """One outbound artifact presented to the proxy for policy + audit.

    ``payload`` is the body/text about to egress. ``destination`` is the
    surface id the allowlist matches (Slack channel id or a channel-qualified
    ``<forge>:<owner/repo>`` slug).
    ``target`` is the human-facing artifact ref for the audit
    (``org/repo#42``). ``authorized_by`` / ``provenance`` are the delegation
    fields the approval dial consumes — which directive/ticket/human sanctioned the send and
    the trust origin of its content.
    """

    channel: SendChannel
    destination: str
    payload: str
    action: str
    target: str = ""
    overlay: str = ""
    authorized_by: str = ""
    provenance: str = field(default_factory=_default_provenance)
    is_self_dm: bool = False
    strict_redaction: bool = False
    #: The repository the send is about, as a path or an address: who reads a forge write.
    about: str = ""
    #: Every string a post's blocks send, shown or not: redaction and the credential check read it, wording never.
    transmitted: str = ""
    #: A question whose breach of the wording rules is noted on it: only a credential value still keeps it back.
    as_written: bool = False

    @classmethod
    def notice(cls, text: str, blocks: list[RawAPIDict] | None, addressee: Addressee) -> "SendRequest":
        """The chat send of a notice to *addressee*; only the owner's own chat has the self-DM carve-out."""
        return cls(
            channel=SendChannel.SLACK,
            destination=addressee.channel or addressee.user_id,
            payload=text,
            action="notify_user",
            is_self_dm=addressee.is_owner,
            strict_redaction=not addressee.is_owner,
            about=addressee.about,
            as_written=addressee.as_written,
        ).with_blocks(blocks)

    def with_blocks(self, blocks: list[RawAPIDict] | None) -> "SendRequest":
        """This chat send with *blocks* under its text: wording reads what they show, the other checks all they send."""
        return replace(
            self, payload=scanned_text(self.payload, blocks), transmitted="\n".join(transmitted_strings(blocks or []))
        )

    def wording_reason(self) -> str:
        """Why the payload's wording keeps it from its readers before any order of the owner's, ``""`` when it may go.

        A chat is read by colleagues unless it is the owner's own or only the factory's admins read it, and nobody reads
        a card there that waits for a channel. A forge write is read by them unless its repository is the owner's own.
        """
        if self.channel is SendChannel.SLACK:
            if self.is_self_dm or not self.destination:
                return ""
            if self.as_written:
                return secret_refusal(self.payload, self.transmitted)
            reason = chat_text_refusal(self.payload, about=self.about, sent=self.transmitted)
            return "" if reason and Addressee.admins_read_alone(self.destination) else reason
        forge = self.channel.value if self.channel.value in FORGES else ""
        return outbound_text_refusal(self.action, self.payload, repo=self.about, forge=forge)

    def held_wording(self) -> str:
        """The refusal :meth:`wording_reason` makes, unless the owner ordered this text; a send with a target waits."""
        from teatree.core.answering.ordered_text import hold_for_the_owner, wording_waived

        reason = self.wording_reason()
        if not reason or wording_waived(self.payload, action=self.action, target=self.target):
            return ""
        if not self.target:
            return f"{COMMENT_CHECK_PREFIX}{reason}"
        hold_for_the_owner(self.payload, action=self.action, target=self.target)
        return f"{COMMENT_CHECK_PREFIX}{reason}; {HELD_FOR_THE_OWNER}"


@dataclass(frozen=True, slots=True)
class SendVerdict:
    """The proxy's decision for one send.

    ``payload`` is the redacted body and ``allowlist_ok`` reports the allowlist check.
    """

    allowed: bool
    payload: str
    allowlist_ok: bool
    redaction_matches: tuple[str, ...] = field(default_factory=tuple)
    reason: str = ""
    redaction_failed: bool = False
    audit_id: int | None = None
    held_for_wording: bool = False

    @property
    def payload_redacted(self) -> bool:
        """True when redaction actually mutated the payload."""
        return bool(self.redaction_matches)

    def record_refusal(self) -> None:
        """The write this verdict let through was refused where it went, for good."""
        if self.audit_id is not None:
            audits = _send_audit()
            audits.objects.filter(pk=self.audit_id).update(allowlist_verdict=audits.Verdict.REFUSED)


def _allowlist(overlay: str) -> list[str]:
    try:
        return list(get_effective_settings(overlay or None).send_proxy_allowlist)
    except Exception:
        logger.warning("send_proxy: allowlist resolution failed for overlay=%r; denying", overlay, exc_info=True)
        return []


def destination_allowed(channel: SendChannel, destination: str, *, overlay: str, is_self_dm: bool = False) -> bool:
    """Whether *destination* is on *overlay*'s send-proxy allowlist.

    The user's own DM (``is_self_dm``) is ALWAYS allowed — the never-lockout
    carve-out so a mis-seeded allowlist can never gate the bot→user notify path.
    Otherwise a destination matches when a ``send_proxy_allowlist`` glob matches
    either the bare ``destination`` or the channel-qualified
    ``<channel>:<destination>`` form (``fnmatch``).
    An empty allowlist denies every non-self destination.
    """
    # Where Notion is written is its write guard's call, made before the proxy.
    if is_self_dm or (channel is SendChannel.OTHER and destination.startswith(NOTION_DESTINATION_PREFIX)):
        return True
    if channel is SendChannel.SLACK and destination.startswith("U") and destination in registered_operator_slack_ids():
        return True
    patterns = _allowlist(overlay)
    if not patterns:
        return False
    bare = destination.removeprefix(f"{channel.value}:")
    qualified = f"{channel.value}:{bare}"
    return any(fnmatch(bare, pat) or fnmatch(qualified, pat) for pat in patterns)


def normalized_forge_repo(ref: str) -> str:
    """Return a host-relative repo path for the forge send audit, or refuse it."""
    from teatree.utils.url_slug import project_slug_from_ref

    repo = project_slug_from_ref(ref) if "://" in ref else ref.strip().strip("/")
    head, sep, rest = repo.partition("/")
    if sep and head.lower() in {"github.com", "gitlab.com"}:
        repo = rest
    if not repo or "://" in repo or "/" not in repo or any(not part for part in repo.split("/")):
        msg = f"forge destination must be owner/repo, got {ref!r}"
        raise OutboundBlockedError(msg)
    return repo


def _redact_terms(overlay: str) -> list[str]:
    """*overlay*'s ``privacy_redact_terms`` — the redaction vocabulary.

    Resolution runs THROUGH the publication privacy gate
    (:func:`~teatree.core.gates.privacy_gate.overlay_privacy_rules`), so redaction and
    the leak gate cannot drift on WHICH terms apply.

    *overlay* is threaded into resolution rather than resolved ambiently: a bare
    ``get_overlay()`` raises ``Multiple overlays found`` wherever more than one overlay
    is installed. A blank *overlay* (the shape ``route_forge_write`` produces) resolves
    to the union of every registered overlay's terms rather than to nothing.

    Best-effort by contract: a genuine resolution failure yields an empty list so
    the hot outbound path can never break on it. The hard stop for a public
    target lives in the leak gate, which fails CLOSED ahead of this.
    """
    try:
        rules = overlay_privacy_rules(overlay)
    except Exception as exc:  # noqa: BLE001 — overlay redact rules are a best-effort add.
        logger.debug("send_proxy: redact-term resolution failed for overlay=%r (%s)", overlay, exc)
        return []
    if rules is None:
        logger.debug("send_proxy: overlay privacy rules unresolvable for overlay=%r — no redaction terms", overlay)
        return []
    return list(rules[0])


def redact_payload(payload: str, *, overlay: str) -> tuple[str, tuple[str, ...]]:
    """Return ``(redacted_payload, matched_terms)`` for *payload*.

    Each WHOLE-TOKEN occurrence of an overlay ``privacy_redact_terms`` entry is
    replaced with :data:`REDACTION_PLACEHOLDER`. Whole-token means the term is
    not preceded or followed by a word character — so a short term never
    surfaces inside a longer word (``op`` inside ``cooperative`` is left alone),
    the same anti-substring property the leak gate enforces. Matching is
    case-insensitive. ``matched_terms`` is the sorted set of terms that actually
    fired (empty when the payload is clean), so a caller can tell a redacted
    payload from an untouched one.
    """
    return _apply_redaction(payload, _redact_terms(overlay))


def _apply_redaction(payload: str, terms: list[str]) -> tuple[str, tuple[str, ...]]:
    if not payload or not terms:
        return payload, ()
    matched: set[str] = set()
    redacted = payload
    for term in terms:
        if not term:
            continue
        # ``(?<!\w)…(?!\w)`` is a whole-token boundary robust to a term that
        # ends in a non-word char (where ``\b`` misbehaves).
        pattern = re.compile(rf"(?<!\w){re.escape(term)}(?!\w)", re.IGNORECASE)
        if pattern.search(redacted):
            matched.add(term)
            redacted = pattern.sub(REDACTION_PLACEHOLDER, redacted)
    return redacted, tuple(sorted(matched))


def route_send(request: SendRequest) -> SendVerdict:
    """Evaluate one outbound send: allowlist + redaction + audit.

    A non-allowlisted destination yields ``allowed=False``. The returned payload
    is redacted and a :class:`SendAudit` row records the decision.
    Audit-write failures are logged without breaking the send.
    """
    closed = project_is_closed(request.channel.value, request.destination, request.target)
    allowlist_ok = _safe_allowlist_check(request) and not closed
    redacted, matches, redaction_failed = _safe_redact(request)
    held = request.held_wording() if allowlist_ok else ""

    verdict = SendVerdict(
        allowed=allowlist_ok and not held and not (request.strict_redaction and redaction_failed),
        payload=redacted,
        allowlist_ok=allowlist_ok,
        redaction_matches=matches,
        reason=(
            f"destination {request.destination!r} is closed to the factory's writes"
            if closed
            else f"destination {request.destination!r} not on the send-proxy allowlist"
            if not allowlist_ok
            else held or ("redaction policy unavailable" if request.strict_redaction and redaction_failed else "")
        ),
        redaction_failed=redaction_failed,
        held_for_wording=bool(held),
    )
    audit = _record_audit(request, verdict)
    return replace(verdict, audit_id=audit.pk if audit is not None else None)


def _safe_allowlist_check(request: SendRequest) -> bool:
    try:
        return destination_allowed(
            request.channel,
            request.destination,
            overlay=request.overlay,
            is_self_dm=request.is_self_dm,
        )
    except Exception as exc:  # noqa: BLE001 — an unreadable allowlist cannot authorize a send.
        logger.warning("send_proxy: allowlist check failed for %s (%s) — treating as denied", request.destination, exc)
        return False


def _strict_redact(request: SendRequest, text: str) -> tuple[str, tuple[str, ...]]:
    rules = overlay_privacy_rules(request.overlay)
    if rules is None:
        message = "redaction policy unavailable"
        raise RuntimeError(message)
    return _apply_redaction(text, list(rules[0]))


def _safe_redact(request: SendRequest) -> tuple[str, tuple[str, ...], bool]:
    try:
        (redacted, matches), (_, unseen) = (
            _strict_redact(request, text) if request.strict_redaction else redact_payload(text, overlay=request.overlay)
            for text in (request.payload, request.transmitted)
        )
    except Exception as exc:  # noqa: BLE001 — redaction is best-effort; a failure leaves the payload unchanged.
        logger.debug("send_proxy: redaction failed (%s) — leaving payload unredacted", exc)
        return request.payload, (), True
    else:
        return redacted, tuple(sorted({*matches, *unseen})), False


def _record_audit(
    request: SendRequest, verdict: SendVerdict | None, *, summary_chars: int | None = _PAYLOAD_SUMMARY_CHARS
) -> "SendAudit | None":
    """Write the :class:`SendAudit` row; a missing verdict denotes private data.

    Fields are pre-truncated to their column widths here (PostgreSQL raises on an
    overlong destination/target) so a pathological ref can never break the audit write.
    """
    from teatree.core.models.send_audit import SendAudit

    forge_writes = forge_write_hook(unreadable=None)

    overlay = request.overlay or pinned_overlay_name()
    try:
        with transaction.atomic():
            audit = SendAudit.objects.create(
                channel=request.channel.value,
                destination=request.destination[:512],
                action=request.action[:64],
                target=request.target[:512],
                overlay=overlay[:255],
                allowlist_verdict=_audit_verdict(verdict) if verdict is not None else SendAudit.Verdict.WARNED,
                redaction_applied=verdict.payload_redacted if verdict is not None else False,
                redaction_matches=list(verdict.redaction_matches) if verdict is not None else [],
                provenance=request.provenance[:32],
                authorized_by=request.authorized_by[:255],
                agent_session_id=(current_session_id() or "")[:255],
                payload_summary=request.payload[:summary_chars],
            )
            if forge_writes is not None:
                forge_writes.remember_audit(audit)
            return audit
    except DatabaseError as exc:
        logger.warning("send_proxy: audit write failed for destination=%s: %s", request.destination, exc)
    except Exception as exc:  # noqa: BLE001 — the audit is a side ledger; never break the send.
        logger.debug("send_proxy: audit record failed for destination=%s: %s", request.destination, exc)
    return None


def record_allowed_write(
    *, item: str, action: str, channel: SendChannel = SendChannel.GITLAB, replaced_text: str = ""
) -> "SendAudit | None":
    request = SendRequest(
        channel=channel, destination=item, payload=replaced_text, action=f"guard:{action}", target=item
    )
    verdict = SendVerdict(allowed=True, payload=replaced_text, allowlist_ok=True)
    return _record_audit(request, verdict, summary_chars=None)


def _audit_verdict(verdict: SendVerdict) -> "SendAudit.Verdict":
    """Map a :class:`SendVerdict` onto the audit verdict enum."""
    verdicts = _send_audit().Verdict
    return verdicts.ALLOWED if verdict.allowed else verdicts.DENIED


def _send_audit() -> "type[SendAudit]":
    from teatree.core.models.send_audit import SendAudit

    return SendAudit


class OutboundBlockedError(RuntimeError):
    """Base for a refused outbound artifact — the leak gate OR the send-proxy said no.

    Lets a forge writer catch both refusal kinds
    (:class:`OutboundLeakError`, :class:`SendBlockedError`) with one ``except`` when
    it degrades a blocked write to a withhold/skip instead of propagating.
    """


class SendBlockedError(OutboundBlockedError):
    """A send was refused because its destination is not allowlisted.

    Raised by a chokepoint that opts to hard-fail on a blocked verdict (the
    on-behalf Slack egress, a forge comment). Callers that instead degrade to a
    no-op / FAILED row inspect ``verdict.allowed`` directly.
    """

    def __init__(self, verdict: SendVerdict) -> None:
        super().__init__(verdict.reason or "send-proxy refused the destination")
        self.verdict = verdict

    @classmethod
    def of(cls, verdict: SendVerdict) -> "SendBlockedError":
        return WordingRefusedError(verdict) if verdict.held_for_wording else cls(verdict)


class OutboundLeakError(OutboundBlockedError):
    """The public-repo leak gate refused a forge body (a customer codename → public forge).

    Raised by :func:`route_forge_write` when
    :func:`teatree.core.gates.privacy_gate.scan_outbound_text` finds a match on a
    public target — the same refusal the MCP ``<forge>_issue_*`` tools already
    surfaced, now shared by every forge writer.
    """

    def __init__(self, result: PrivacyGateResult) -> None:
        super().__init__(format_refusal(result))
        self.result = result


class WordingRefusedError(SendBlockedError):
    """The send's wording keeps it from its readers; the text waits for the owner's order."""


class OwnerWordsRefusedError(OutboundBlockedError):
    """A forge body reproduced the owner's recorded words; the destination's visibility plays no part."""

    def __init__(self, verdict: verbatim_paste.Verdict) -> None:
        super().__init__(f"verbatim owner-words check refused the write: {paraphrase_instruction(verdict)}")
        self.verdict = verdict


def channel_for_forge(forge: str) -> SendChannel:
    """Map a forge id (``"github"`` / ``"gitlab"``) to its :class:`SendChannel`, else OTHER."""
    try:
        return SendChannel(forge)
    except ValueError:
        return SendChannel.OTHER


def forge_from_url(url: str) -> str:
    """Best-effort forge id for a forge URL — ``"github"`` / ``"gitlab"`` / ``""``.

    Lets a writer that only holds an issue/PR URL name the forge for
    :func:`route_forge_write` without a backend round-trip. An unrecognised host
    yields ``""`` — the seam then routes the audit through
    :attr:`SendChannel.OTHER` and the leak gate fails CLOSED (scans), so an
    unknown host is the SAFE (over-scanned) direction, never a skipped scan.
    """
    lowered = url.lower()
    if "github.com" in lowered:
        return SendChannel.GITHUB.value
    if "gitlab.com" in lowered:
        return SendChannel.GITLAB.value
    return ""


def record_private_audit(*, forge: str, repo: str, action: str, target: str, text: str) -> None:
    """Keep a full issue judgment in the control DB without routing it to a forge."""
    request = SendRequest(
        channel=SendChannel.OTHER,
        destination=f"{PRIVATE_JUDGMENT_DESTINATION_PREFIX}{forge}:{repo.strip()}",
        payload=text,
        action=action,
        target=target,
    )
    _record_audit(request, None, summary_chars=None)


def route_forge_write(*, forge: str, repo: str, text: str, action: str, target: str) -> str:
    """Screen one outbound forge body through the leak gate + send-proxy, or refuse.

    THE core seam every forge issue/comment write routes its outbound text
    through — the MCP ``<forge>_issue_*`` tools, the dream loop's umbrella /
    memory-gap filers, and the ``t3``
    ticket / test-plan CLIs — so the public-repo leak gate AND the
    audit/allowlist/redaction fire IDENTICALLY on every surface: internal loop and CLI
    writers pass the same scrub as the MCP tools.

    The public-repo leak gate (:func:`~teatree.core.gates.privacy_gate.scan_outbound_text`)
    refuses when *text* carries a customer codename bound for a public forge; the
    send-proxy (:func:`route_send`) then audits the send, applies the per-overlay
    allowlist, and redacts matching terms. Returns the body to post. Raises
    :class:`OutboundLeakError` on a leak or :class:`SendBlockedError` on a
    non-allowlisted destination — both
    :class:`OutboundBlockedError` — so a leaking or blocked write is stopped
    before the backend call. An empty body is a no-op pass-through (no scan, no
    audit). A ``backlog_sweep`` task's write outside the sweep's repositories raises
    :class:`~teatree.core.issue_writes.sweep_attribution.SweepScopeRefusedError`, empty or not.
    """
    from teatree.core.issue_writes.sweep_attribution import refuse_outside_loop_sweep_scope

    refuse_outside_loop_sweep_scope(repo)
    if not text:
        return text
    repo = normalized_forge_repo(repo)
    owner_words = owner_words_verdict(text)
    reproduced = owner_words.outcome == verbatim_paste.REPRODUCED
    get_resolver(RULE_DECIDED)("owner_words", text, repo, reproduced=reproduced)
    if reproduced:
        raise OwnerWordsRefusedError(owner_words)
    scan = scan_outbound_text(text=text, target_repo=repo, forge=forge)
    if scan.refused:
        raise OutboundLeakError(scan)
    verdict = route_send(
        SendRequest(
            channel=channel_for_forge(forge),
            destination=f"{channel_for_forge(forge).value}:{repo}",
            payload=text,
            action=action,
            target=target,
            about=repo,
        ),
    )
    if not verdict.allowed:
        raise SendBlockedError.of(verdict)
    return verdict.payload


__all__ = [
    "NOTION_DESTINATION_PREFIX",
    "PRIVATE_JUDGMENT_DESTINATION_PREFIX",
    "REDACTION_PLACEHOLDER",
    "OutboundBlockedError",
    "OutboundLeakError",
    "SendBlockedError",
    "SendChannel",
    "SendRequest",
    "SendVerdict",
    "channel_for_forge",
    "destination_allowed",
    "forge_from_url",
    "read_posting_credential",
    "record_private_audit",
    "redact_payload",
    "route_forge_write",
    "route_send",
]
