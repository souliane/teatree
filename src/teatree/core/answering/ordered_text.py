"""The one text the owner ordered posted, after seeing it, passes the wording screen once, on that merge request only.

When the verified owner orders a post in their own chat and names the merge request, the text their order refers to (the
lines they quote in it, else the message that reply answers) is recorded as a grant on :data:`ORDERED_TEXT_GATE`,
keyed by that merge request, the act and the exact text. A post the wording screen keeps back is held for them. An
order naming only a bare number looks for the one held post on a merge request of that number in a repository this
instance watches: the first such order shows them its text and full target in their chat, and the same order after that
binds it; none or several are asked about in one line. A post of exactly the ordered text, there, skips only the
wording screen, once; a text carrying a credential is never shown or bound this way, and the leak scan, the allowlist
and the redaction run on it as on any post.
"""

import hashlib
import html
import re
from collections.abc import Callable, Collection
from dataclasses import dataclass
from typing import TYPE_CHECKING

from django.db import transaction

from teatree.core.asking.ladder import record_internal
from teatree.core.backend_protocols import MessagingBackend
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.owner_grant import OwnerGrant
from teatree.core.models.owner_grant_use import OwnerGrantUse
from teatree.hooks.gate_escape import ORDERED_TEXT_GATE
from teatree.utils.credential_scrub import credential_kind
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.answering.on_behalf_order import AdminOrder
    from teatree.core.notify_types import NotifyOutcome

_SLACK_LINK = re.compile(r"<(https?://[^|>\s]+)(?:\|[^>]*)?>")
_FENCED = re.compile(r"```\n?(.*?)```", re.DOTALL)
_WHITESPACE = re.compile(r"\s+")
_QUOTE_MARKS = ("&gt;", ">")


def normalized(text: str) -> str:
    """The text as the owner read it: Slack's link markup and escapes undone, runs of whitespace as one space."""
    return _WHITESPACE.sub(" ", html.unescape(_SLACK_LINK.sub(r"\1", text))).strip()


def _quoted_runs(text: str) -> list[str]:
    runs: list[list[str]] = []
    previous = False
    for line in text.splitlines():
        stripped = line.lstrip()
        is_quote = stripped.startswith(_QUOTE_MARKS)
        if is_quote and not previous:
            runs.append([])
        if is_quote:
            runs[-1].append(stripped.removeprefix("&gt;").removeprefix(">").strip())
        previous = is_quote
    return ["\n".join(run) for run in runs]


def shown_parts(text: str) -> list[str]:
    """The message itself, each fenced block and each run of quoted lines: what a draft is shown as."""
    parts = [text, *_FENCED.findall(text), *_quoted_runs(text)]
    return [part for part in dict.fromkeys(parts) if normalized(part)]


def _target(merge_request: str) -> str:
    ref = pr_ref_from_url(merge_request)
    return (f"{ref.slug}!{ref.pr_id}" if ref is not None else merge_request).strip().casefold()


def ordered_subject(merge_request: str, action: str, text: str) -> str:
    digest = hashlib.sha256(normalized(text).encode()).hexdigest()
    return f"{_target(merge_request)}|{action}|text:{digest}"


def referred_text(backend: MessagingBackend, order: "AdminOrder") -> str:
    """The text the order points at: the lines it quotes, else the message its thread reply answers, else none."""
    if quoted := _quoted_runs(order.text):
        return "\n\n".join(quoted)
    if not order.thread_ts:
        return ""
    return str(backend.fetch_message(channel=order.channel, ts=order.thread_ts).get("text") or "")


#: Records the owner's grant on :data:`ORDERED_TEXT_GATE` for one subject; the owner-grant recorder supplies it.
type Grant = Callable[[str], object]


def record_ordered_text(
    backend: MessagingBackend, order: "AdminOrder", *, merge_requests: tuple[str, ...], action: str, grant: Grant
) -> int:
    """Grant the text *order* refers to as ordered for *action* on each of *merge_requests*; how many were granted."""
    referred = referred_text(backend, order)
    parts = shown_parts(referred) if referred else []
    subjects = {ordered_subject(merge_request, action, part) for merge_request in merge_requests for part in parts}
    return sum(1 for subject in subjects if _grant_once(subject, grant))


@dataclass(frozen=True, slots=True)
class OrderReply:
    """How an order is answered in the chat (*say*, returning whether the reply was delivered) and its text granted."""

    say: Callable[[str], "NotifyOutcome"]
    grant: Grant


def _grant_once(subject: str, grant: Grant) -> bool:
    if OwnerGrant.objects.naming(ORDERED_TEXT_GATE, subject) is not None:
        return False
    grant(subject)
    return True


_HELD_PREFIX = "held-post:"
_HELD_TEXT = "held_text"
_SHOWN_IN = "shown_in"


def hold_for_the_owner(text: str, *, action: str, target: str) -> None:
    """Keep a post the wording screen kept back, so the owner's order can name it by its merge request's number."""
    subject = ordered_subject(target, action, text)
    record_internal(
        f"A post waits for the owner's word on {_target(target)}",
        dedupe_marker=f"{_HELD_PREFIX}{hashlib.sha256(subject.encode()).hexdigest()[:40]}",
        fields={"evidence": {_HELD_TEXT: text, "target": _target(target), "action": action}},
    )


def _numbered_in(target: str, number: int, watched: Collection[str]) -> bool:
    slug, _, iid = target.rpartition("!")
    return iid == str(number) and slug.casefold() in watched


def _held(number: int, action: str, watched: Collection[str]) -> list[DeferredQuestion]:
    rows = DeferredQuestion.internal_pending().filter(dedupe_marker__startswith=_HELD_PREFIX)
    return [
        row
        for row in rows
        if row.evidence.get("action") == action and _numbered_in(str(row.evidence.get("target", "")), number, watched)
    ]


def _delivered(reply: "NotifyOutcome") -> bool:
    return reply.sent and bool(reply.ts)


def bind_held_post(
    order: "AdminOrder", number: int, *, action: str, watched: Collection[str], reply: OrderReply
) -> None:
    """Bind the one post held on a watched merge request numbered *number*, once they have seen it in this chat.

    *reply* posts one line in their chat and grants the bound text. The first order shows them the held text and
    its full target and binds nothing; the row is marked shown only once the chat confirmed that reply. None held there,
    or several, is asked about in one message.
    """
    held = _held(number, action, watched)
    if len(held) != 1:
        waiting = ", ".join(sorted(str(row.evidence["target"]) for row in held)) or "none in a watched repository"
        reply.say(
            f"Which post did you mean on {number}? Posts waiting there: {waiting}. Reply with the merge request link."
        )
        return
    row = held[0]
    target, text = str(row.evidence["target"]), str(row.evidence[_HELD_TEXT])
    if credential_kind(text):
        reply.say(f"The post waiting on {target} carries a credential, so it is neither shown nor sent.")
        return
    if row.evidence.get(_SHOWN_IN) != order.channel:
        quoted = "\n".join(f"> {line}" for line in text.splitlines() or [""])
        shown = reply.say(
            f"This post waits for your word on {target}. Say the same again here to send it as it is:\n{quoted}"
        )
        if _delivered(shown):
            DeferredQuestion.objects.filter(pk=row.pk).merge_evidence({_SHOWN_IN: order.channel})
        return
    _grant_once(ordered_subject(target, action, text), reply.grant)
    row.mark_stale("the owner ordered it posted", resolver_id="owner_order")


def wording_waived(text: str, *, action: str, target: str) -> bool:
    """Spend the owner's order of exactly *text* for *action* on *target*, once; never for a text with a credential."""
    if credential_kind(text):
        return False
    subject = ordered_subject(target, action, text)
    with transaction.atomic():
        grant = OwnerGrant.objects.naming(ORDERED_TEXT_GATE, subject)
        if grant is None or OwnerGrantUse.objects.filter(grant=grant).exists():
            return False
        OwnerGrantUse.objects.create(
            grant=grant, gate=ORDERED_TEXT_GATE, actor=action, subject=subject, verified=grant.quote_found
        )
    return True


__all__ = [
    "ORDERED_TEXT_GATE",
    "OrderReply",
    "bind_held_post",
    "hold_for_the_owner",
    "ordered_subject",
    "record_ordered_text",
    "shown_parts",
    "wording_waived",
]
