"""The owner is told about every merge the factory itself made that has no audit record.

A merge nobody audited is a security signal, so its alert is an obligation, not a log line. The first time the
scanner sees one, an :class:`~teatree.core.models.EscalationRequest` row records that the owner is owed it. That row
survives a restart and the scanner's look-back window; the model words it, the verified DM sends it, and a failure at
either step is counted on the row, retried once an hour, and named by ``t3 doctor check`` and the statusline until
the owner has it or the merge gets an audit.

The model reads only facts the factory controls. The request's title is text people wrote: it never reaches the
model, and the factory sets it as the link's words once the alert is worded, only where it passes the message rules;
a wording the rules refuse with the title is tried with "This merge request" before it counts as not worded.
After ``MAX_ESCALATION_ATTEMPTS`` failed attempts the factory's own fixed wording goes out instead of another model
turn, so neither the model nor the title can hold the alert back.
"""

import importlib
import logging
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace

from teatree.agents.data_fence import clean_line
from teatree.core.modelkit.notify_policy import NotifyAudience
from teatree.core.modelkit.question_card import MAX_CARD_TITLE_CHARS, safe_card_title
from teatree.core.models import BotPing, EscalationRequest, MergeAudit
from teatree.core.models.pending_pull_request import MAX_ESCALATION_ATTEMPTS, UNAUDITED_MERGE_KIND
from teatree.core.notify import NotifyKind
from teatree.loop.scanners.base import ScanSignal
from teatree.messaging import NotifyResult, notify_with_fallback

logger = logging.getLogger(__name__)

type MergeNotifier = Callable[..., NotifyResult]
type AlertComposer = Callable[[Mapping[str, str]], str | None]

SIGNAL_KIND = "merge.unaudited"
NOT_WORDED = "the model could not word the alert"
NEUTRAL_TITLE = "This merge request"
_TRAILING_REFERENCE = re.compile(r"\s*\([\w./-]*[#!]\d+\)$")


def alert_key(payload: Mapping[str, object]) -> str:
    return f"unaudited-merge:{payload['slug']}#{payload['pr_id']}:{str(payload['merged_sha'])[:12]}"


def _marker(payload: Mapping[str, object]) -> str:
    return f"{UNAUDITED_MERGE_KIND}:{str(payload['merged_sha'])[:12]}"


def _plain(written: object, fallback: str) -> str:
    return safe_card_title(_TRAILING_REFERENCE.sub("", clean_line(str(written or ""), None)), fallback)


def _refusals(text: str, url: str) -> list[object]:
    contract = importlib.import_module("teatree.core.owner_dm.admin_post_contract")
    composer = importlib.import_module("teatree.loop.owner_card_composer")
    return [*contract.problems(contract.AdminMessage(channel="", text=text)), *composer.foreign_links(text, (url,))]


@dataclass(frozen=True, slots=True)
class _ShownMerge:
    """The merge as the alert shows it: the title and the merger people wrote appear only where they read plainly."""

    url: str
    merged_at: str
    reviewed: bool
    held: bool
    title: str = NEUTRAL_TITLE
    merged_by: str = ""

    @classmethod
    def of(cls, payload: Mapping[str, object]) -> "_ShownMerge":
        shown = cls(
            str(payload["url"]),
            str(payload["merged_at"]),
            bool(payload["independent_review_at_head"]),
            bool(payload["hold_at_head"]),
        )
        shown = shown.showing(merged_by=_plain(payload["merged_by"], ""))
        title = _plain(payload.get("title"), NEUTRAL_TITLE)
        return shown.showing(title=title) if len(title) <= MAX_CARD_TITLE_CHARS else shown

    def showing(self, **written: str) -> "_ShownMerge":
        candidate = replace(self, **written)
        return candidate if all(written.values()) and not _refusals(candidate.fixed_alert(), self.url) else self

    def untitled(self) -> "_ShownMerge":
        return replace(self, title=NEUTRAL_TITLE)

    @property
    def _link(self) -> str:
        subject = importlib.import_module("teatree.core.modelkit.card_subject").CardSubject
        return str(subject.merge_request(self.url, self.title).link())

    def facts(self) -> dict[str, str]:
        return {
            "pull_request_url": self.url,
            **({"merged_by": self.merged_by} if self.merged_by else {}),
            "merged_at": self.merged_at,
            "independent_review_at_head": "yes" if self.reviewed else "no",
            "hold_at_head": "yes" if self.held else "no",
            "audit_record": "none: no merge audit row exists for this commit",
        }

    def titled(self, worded: str) -> str:
        return re.sub(rf"<{re.escape(self.url)}(?:\|[^>]*)?>", lambda _found: self._link, worded)

    def fixed_alert(self) -> str:
        by = f" by {self.merged_by}" if self.merged_by else ""
        review = "an independent review" if self.reviewed else "no independent review"
        hold = " and a hold was standing" if self.held else ""
        return (
            f"{self._link} was merged{by} with no merge audit record; {review} passed at its head{hold}. "
            "Check it was meant, or revert it."
        )


def _compose_alert(facts: Mapping[str, str]) -> str | None:
    return importlib.import_module("teatree.loop.owner_card_composer").compose_alert(facts)


def _worded(merge: _ShownMerge, word: AlertComposer) -> str | None:
    if not (worded := word(merge.facts())):
        return None
    texts = dict.fromkeys((merge.titled(worded), merge.untitled().titled(worded)))
    return next((text for text in texts if not _refusals(text, merge.url)), None)


def _owe(payload: Mapping[str, object]) -> None:
    """Record that the owner is owed this alert, once; a merge that is audited or already told is not owed."""
    marker = _marker(payload)
    sha = str(payload["merged_sha"])
    if EscalationRequest.objects.filter(dedupe_marker=marker).exists():
        return
    if MergeAudit.objects.filter(merged_sha__iexact=sha).exists() or BotPing.delivered_keys([alert_key(payload)]):
        return
    EscalationRequest.objects.create(
        situation_kind=UNAUDITED_MERGE_KIND,
        dedupe_marker=marker,
        facts=_ShownMerge.of(payload).facts(),
        decision="",
        private_context={"signal": dict(payload)},
    )


def _deliver(request: EscalationRequest, *, send: MergeNotifier, word: AlertComposer) -> None:
    payload = request.private_context["signal"]
    key = alert_key(payload)
    if MergeAudit.objects.filter(merged_sha__iexact=str(payload["merged_sha"])).exists():
        request.mark_resolved("the merge has an audit record")
        return
    if BotPing.delivered_keys([key]):
        request.mark_recorded()
        return
    merge = _ShownMerge.of(payload)
    text = merge.fixed_alert() if request.attempts >= MAX_ESCALATION_ATTEMPTS else _worded(merge, word)
    if text is None:
        request.record_rejected_composition(error=NOT_WORDED)
        logger.warning("unaudited merge alert %s could not be worded; nothing was sent, retrying in an hour", key)
        return
    result = send(text, kind=NotifyKind.INFO, idempotency_key=key, audience=NotifyAudience.ADMIN_ESCALATION)
    if not result.delivered:
        request.record_rejected_composition(error="the alert was worded but not delivered")
        return
    request.mark_recorded()


def record_unaudited_merges(
    signals: Iterable[ScanSignal], *, notify: MergeNotifier | None = None, compose: AlertComposer | None = None
) -> None:
    """Record what the scan found as owed and deliver what is due; never raises out of the tick.

    The obligation rows are read on every tick, so a database that is locked or not reachable must cost this
    tick's pass and nothing else: the rows are still there next tick, and the scanner names the merge again
    until it is recorded.
    """
    send = notify or notify_with_fallback
    word = compose or _compose_alert
    try:
        for signal in signals:
            if signal.kind != SIGNAL_KIND:
                continue
            try:
                _owe(signal.payload)
            except Exception:
                logger.exception("could not record the unaudited merge alert for %s", signal.payload.get("pr_id"))
        for request in EscalationRequest.objects.unsent_alerts():
            if not request.retry_is_due():
                continue
            try:
                _deliver(request, send=send, word=word)
            except Exception as exc:
                logger.exception("unaudited merge alert %s failed", request.dedupe_marker)
                request.record_rejected_composition(error=f"{type(exc).__name__} while wording or sending the alert")
    except Exception:
        logger.exception("unaudited merge alerts could not be read this tick (database locked or unavailable)")
