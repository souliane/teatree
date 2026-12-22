"""What the owner-ask store holds right now: one document that `status`, `show` and the snapshot share."""

import datetime as dt
from collections.abc import Iterable
from dataclasses import dataclass
from typing import TYPE_CHECKING, TypedDict

from django.db.models import Count
from django.utils import timezone

from teatree.ops.models.owner_ask import OwnerAsk, OwnerAskError, OwnerAskEvent
from teatree.ops.models.owner_ask_confirmation import Confirmation
from teatree.ops.models.owner_ask_message import OwnerAskMessage
from teatree.ops.models.owner_ask_vocabulary import WATCH_DUTY_PREFIX, AskState
from teatree.owner_asks import retirements
from teatree.owner_asks.links import AskLinks, links_line, links_of
from teatree.owner_asks.obligation_counts import obligation_counts, obligation_fields
from teatree.owner_asks.owner_ask_pointer import ASKS_COMMAND, short_digest
from teatree.owner_asks.owner_ask_settings import stale_after_hours
from teatree.owner_asks.retirements import RetirementDocument
from teatree.utils.command_redaction import scrub

if TYPE_CHECKING:
    from teatree.ops.models import Operator

SNIPPET_CHARACTERS = 280


def shown(words: str, *, cap: int | None = SNIPPET_CHARACTERS) -> str:
    redacted = scrub(words)
    return redacted if cap is None or len(redacted) <= cap else f"{redacted[: cap - 1]}…"


class VersionDocument(TypedDict):
    number: int
    kind: str
    status: str
    author: str
    summary: str


class AskDocument(TypedDict):
    id: int
    state: str
    title: str
    asker: str
    ticket: str | None
    last_evidence_at: str
    idle_hours: float
    stale: str
    stalled: str
    times_asked: int
    unattended: str
    waiting_until: str
    standing: bool
    next_step: str
    worker: str
    versions: list[VersionDocument]


class MessageDocument(TypedDict):
    id: int
    key: str
    source_ref: str
    text_sha256: str
    summary: str


class AskDetail(AskDocument):
    plan: str
    messages: list[MessageDocument]
    events: list[str]
    links: AskLinks


class UnfiledDocument(TypedDict):
    id: int
    key: str
    asker: str
    source_ref: str
    summary: str


class StatusDocument(TypedDict):
    stale_after_hours: int
    counts: dict[str, int]
    obligations: dict[str, int]
    asks: list[AskDocument]
    unfiled: list[UnfiledDocument]
    retirements: list[RetirementDocument]


@dataclass(frozen=True, slots=True)
class Report:
    document: StatusDocument
    needs_attention: bool


def ask_document(
    ask: OwnerAsk, *, cap: int | None, idle: dt.timedelta, why_stale: str, why_stalled: str = ""
) -> AskDocument:
    return {
        "id": ask.pk,
        "state": ask.state,
        "title": shown(ask.title),
        "asker": ask.asker.gitlab_handle if ask.asker else ask.raised_by,
        "ticket": ask.ticket.issue_url if ask.ticket else None,
        "last_evidence_at": ask.last_evidence_at.isoformat(),
        "idle_hours": round(idle.total_seconds() / 3600, 1),
        "stale": why_stale,
        "stalled": why_stalled,
        "times_asked": ask.times_asked,
        "unattended": "",
        "waiting_until": ask.wait_until.date().isoformat()
        if ask.wait_until and ask.wait_until > timezone.now()
        else "",
        "standing": ask.origin_key.startswith(WATCH_DUTY_PREFIX),
        "next_step": ask.next_step,
        "worker": shown(ask.worker),
        "versions": [
            {
                "number": v.number,
                "kind": v.kind,
                "status": v.status,
                "author": v.author,
                "summary": shown(v.statement, cap=cap),
            }
            for v in ask.versions.all()
        ],
    }


def _unfiled_documents(messages: Iterable[OwnerAskMessage]) -> list[UnfiledDocument]:
    return [
        {
            "id": message.pk,
            "key": message.durable_key,
            "asker": message.asker.gitlab_handle,
            "source_ref": shown(message.source_ref),
            "summary": shown(message.summary),
        }
        for message in messages
    ]


def build(now: dt.datetime, *, captures_for: "Operator | None" = None) -> Report:
    from teatree.owner_asks import stall

    hours = stale_after_hours()
    idle_rows = set(OwnerAsk.objects.stale(now=now, hours=hours).values_list("pk", flat=True))
    changed_rows = set(OwnerAsk.objects.unverified().values_list("pk", flat=True))
    stalls = {found.ask.pk: found.cause for found in stall.stalled(now)}
    unattended = {ask.pk for ask in stall.unattended(now)}
    fallbacks = retirements.pending()
    pending_messages = OwnerAskMessage.objects.unfiled()
    unfiled = _unfiled_documents(
        (pending_messages & OwnerAskMessage.objects.request_messages()).select_related("asker")
    )
    captures = (
        _unfiled_documents(
            (pending_messages & OwnerAskMessage.objects.captures_by(captures_for)).select_related("asker")
        )
        if captures_for is not None
        else []
    )
    open_asks = (
        OwnerAsk.objects.open().with_times_asked().select_related("asker", "ticket").prefetch_related("versions")
    )

    def why(ask: OwnerAsk) -> str:
        if ask.pk in changed_rows:
            return "evidence changed since it was recorded"
        return f"no evidence for {hours}h" if ask.pk in idle_rows else ""

    asks = [
        ask_document(
            ask,
            cap=SNIPPET_CHARACTERS,
            idle=now - ask.last_evidence_at,
            why_stale=why(ask),
            why_stalled=stalls.get(ask.pk, ""),
        )
        for ask in open_asks
    ]
    for row in asks:
        if row["id"] in unattended:
            row["unattended"] = "raised repeatedly with no active worker"
    counts = dict.fromkeys(AskState.values, 0) | {
        row["state"]: row["n"] for row in OwnerAsk.objects.values("state").annotate(n=Count("pk"))
    }
    document: StatusDocument = {
        "stale_after_hours": hours,
        "counts": counts,
        "obligations": obligation_counts(now),
        "asks": asks,
        "unfiled": [*unfiled, *captures],
        "retirements": fallbacks,
    }
    breached = any(row["state"] == "breached" for row in fallbacks)
    return Report(
        document=document,
        needs_attention=bool(idle_rows or changed_rows or stalls or unattended or unfiled or breached),
    )


def detail(ask_id: int) -> AskDetail:
    ask = OwnerAsk.objects.with_times_asked().select_related("asker", "ticket").filter(pk=ask_id).first()
    if ask is None:
        msg = f"no ask:{ask_id}"
        raise OwnerAskError(msg)
    now = timezone.now()
    live = next((row for row in build(now).document["asks"] if row["id"] == ask.pk), None)
    document = AskDetail(
        **ask_document(
            ask,
            cap=None,
            idle=now - ask.last_evidence_at,
            why_stale=live["stale"] if live else "",
            why_stalled=live["stalled"] if live else "",
        ),
        plan=plan_line(ask),
        messages=[
            {
                "id": m.pk,
                "key": m.durable_key,
                "source_ref": shown(m.source_ref, cap=None),
                "text_sha256": m.text_sha256,
                "summary": shown(m.summary, cap=None),
            }
            for m in ask.messages.all()
        ],
        events=[_event_line(event) for event in ask.events.all()],
        links=links_of(ask),
    )

    document["unattended"] = live["unattended"] if live else ""
    return document


def plan_line(ask: OwnerAsk) -> str:
    confirmation = Confirmation(ask)
    if (plan := confirmation.plan) is not None:
        return f"plan v{plan.version} confirmed by {plan.confirmed_by} at {plan.confirmed_at:%Y-%m-%d %H:%M}"
    if confirmation.is_parked:
        return "waits for the person's yes to the reading it was restated as"
    return "" if confirmation.build_refusal is None else "no reading is confirmed, so nothing is built yet"


def _event_line(event: OwnerAskEvent) -> str:
    moved = f"{event.from_state}>{event.to_state}" if event.to_state else ""
    at = f"{event.created_at:%Y-%m-%d %H:%M}"
    return f"{at} {event.kind} {moved} {event.ref_kind} {shown(event.ref)} {shown(event.observed)}".strip()


def status_lines(document: StatusDocument) -> list[str]:
    lines = [
        " ".join(f"{state}={n}" for state, n in document["counts"].items()),
        " ".join(f"{name}={n}" for name, n in obligation_fields(document["obligations"]).items()),
    ]
    for ask in document["asks"]:
        marker = f"  STALE ({ask['stale']})" if ask["stale"] else ""
        marker += f"  STALLED ({ask['stalled']})" if ask["stalled"] else ""
        marker += f"  UNATTENDED ({ask['unattended']})" if ask["unattended"] else ""
        marker += f"  WAITING until {ask['waiting_until']}" if ask["waiting_until"] else ""
        repeat = f" x{ask['times_asked']}" if ask["times_asked"] > 1 else ""
        lines.append(f"ask:{ask['id']}{repeat}\t{ask['state']}\t{ask['idle_hours']}h idle\t{ask['title']}{marker}")
    lines += [f"UNFILED message:{m['id']}\t{m['key']}\t{m['source_ref']}\t{m['summary']}" for m in document["unfiled"]]
    lines += [f"RETIREMENT {r['state'].upper()} {r['fallback']}: needs {r['needs']}" for r in document["retirements"]]
    return lines


def is_accounted_for(ask: AskDocument) -> bool:
    """An open ask the owner put on hold, or the watch's own standing record, unless it went stale or stalled."""
    return bool(ask["waiting_until"] or ask["standing"]) and not ask["stale"] and not ask["stalled"]


def detail_lines(document: AskDetail) -> list[str]:
    head = f"ask:{document['id']} {document['state']} {document['title']}"
    versions = [
        f"  v{v['number']} {v['kind']} {v['status']} ({v['author']}): {v['summary']}" for v in document["versions"]
    ]
    return [
        head,
        f"  times asked: {document['times_asked']}",
        f"  links: {links_line(document['links'])}",
        *([f"  UNATTENDED ({document['unattended']})"] if document["unattended"] else []),
        *([f"  {document['plan']}"] if document["plan"] else []),
        *versions,
        *(
            f"  message {m['id']} at {m['source_ref']} (sha256 {short_digest(m['text_sha256'])}): {m['summary']}"
            for m in document["messages"]
        ),
        *(f"  {e}" for e in document["events"]),
    ]


COORDINATOR_ASKS = 10


def coordinator_rows() -> tuple[str, ...]:
    """The open asks, newest first, as pointer and scrubbed title: the coordinator's context never holds the words."""
    now = timezone.now()
    open_asks = OwnerAsk.objects.open().order_by("-pk")
    listed = list(open_asks[:COORDINATOR_ASKS])
    rows = [
        f"ask:{ask.pk} | {ask.state} | asked {_age(now - ask.created_at)} ago by {ask.raised_by} | {shown(ask.title)}"
        for ask in listed
    ]
    if (total := open_asks.count()) > len(listed):
        rows.append(f"{total - len(listed)} more open asks not listed")
    return (f"the full record of one: {ASKS_COMMAND} show <id>", *rows) if rows else ()


def _age(elapsed: dt.timedelta) -> str:
    return f"{elapsed.days}d" if elapsed.days else f"{elapsed.seconds // 3600}h"
