"""One-time entry of the hand-kept ledger and of DM-born tickets: each row at the state it can prove, no more."""

import datetime as dt
import json
import re
from collections import Counter
from dataclasses import dataclass, field
from pathlib import Path

from django.db import transaction

from teatree.core.models import Ticket
from teatree.core.models.pending_chat_injection import PendingChatInjection
from teatree.ops.models import Operator
from teatree.ops.models.owner_ask import OwnerAsk
from teatree.ops.models.owner_ask_message import Origin, OwnerAskMessage
from teatree.ops.models.owner_ask_values import Evidence
from teatree.ops.models.owner_ask_vocabulary import (
    CLOSING_STATES,
    Actor,
    AskSource,
    AskState,
    RefKind,
    VersionKind,
    forward_steps,
)
from teatree.owner_asks.delivery import deliver
from teatree.owner_asks.markdown import names_owner, parse_line
from teatree.owner_asks.owner_ask_pointer import fingerprint_of
from teatree.owner_asks.verify import read_each

_DM_ORIGIN = re.compile(r"#slack=(?P<channel>[^/]+)/(?P<ts>[^/]+)/dm$")
_IMPORTED = Evidence(RefKind.NOTE, "ledger", "imported from the hand-kept ledger")
_NOT_RE_READ = Evidence(
    RefKind.NOTE, "ledger", "recorded as delivered, but no artefact could be read back as delivered at import"
)
KEY_DIGEST_CHARACTERS = 16
CHANGE_KINDS = (VersionKind.NARROW, VersionKind.DEFER, VersionKind.REWORD)


class LedgerError(ValueError):
    pass


@dataclass(slots=True)
class ImportReport:
    source: str = "ledger"
    seen: Counter[str] = field(default_factory=Counter)
    created: list[int] = field(default_factory=list)
    already_imported: int = 0
    closed: int = 0


def load_rows(path: str) -> list[object]:
    try:
        rows = json.loads(Path(path).read_text(encoding="utf-8"))["asks"]
    except (OSError, ValueError, KeyError, TypeError) as exc:
        msg = f"{path} is not a ledger export with an asks list: {exc!r}"
        raise LedgerError(msg) from exc
    if not isinstance(rows, list):
        msg = f"{path}: asks is not a list"
        raise LedgerError(msg)
    return rows


def _key(text_sha256: str, occurrence: int = 1) -> str:
    short = text_sha256[:KEY_DIGEST_CHARACTERS]
    return f"import:{short}" if occurrence == 1 else f"import:{occurrence}:{short}"


def _row(number: int, row: object) -> dict:
    if not isinstance(row, dict) or not isinstance(row.get("text"), str) or not row["text"].strip():
        msg = f"ledger row {number} has no text"
        raise LedgerError(msg)
    if not isinstance(row.get("summary"), str) or not row["summary"].strip():
        msg = f"ledger row {number} has no summary: the store keeps a summary of the words, never the words"
        raise LedgerError(msg)
    if row.get("state") not in AskState.values:
        msg = f"ledger row {number} has no known state: {row.get('state')!r}"
        raise LedgerError(msg)
    if (row.get("change_kind") or VersionKind.NARROW) not in CHANGE_KINDS:
        msg = f"ledger row {number} has no known change_kind: {row.get('change_kind')!r}"
        raise LedgerError(msg)
    evidence = row.get("evidence") or []
    if not isinstance(evidence, list) or not all(isinstance(item, dict) for item in evidence):
        msg = f"ledger row {number}: evidence is not a list of {{kind, ref}} references"
        raise LedgerError(msg)
    return row


def _advance(ask: OwnerAsk, target: str, evidence: list[dict]) -> None:
    delivers = target == AskState.DELIVERED
    for step in forward_steps(AskState.ASKED, AskState.IN_FLIGHT if delivers else target):
        ask.advance(step, _IMPORTED, actor=Actor.AGENT)
    read_backs = (reading.evidence for reading in read_each(evidence) if not reading.failure)
    if delivers and deliver(ask, read_backs, actor=Actor.AGENT) is None:
        ask.record_evidence(_NOT_RE_READ, actor=Actor.AGENT)


def import_row(number: int, raw: object, owner: Operator, report: ImportReport) -> None:
    row = _row(number, raw)
    if row["state"] in CLOSING_STATES:
        report.closed += 1
        return
    fingerprint = fingerprint_of(row["text"])
    report.seen[fingerprint.text_sha256] += 1
    key = _key(fingerprint.text_sha256, report.seen[fingerprint.text_sha256])
    if OwnerAskMessage.objects.filter(durable_key=key).exists():
        report.already_imported += 1
        return
    with transaction.atomic():
        message = OwnerAskMessage.objects.capture(
            fingerprint=fingerprint,
            source=AskSource.IMPORT,
            durable_key=key,
            asker=owner,
            origin=Origin(source_ref=f"{report.source}#row{number}", summary=row["summary"]),
        )
        ask = message.file()
        _advance(ask, row["state"], list(row.get("evidence") or []))
        if row.get("changed_without_ok"):
            kind = VersionKind(row.get("change_kind") or VersionKind.NARROW)
            ask.propose_version(kind, str(row["changed_without_ok"]), author=Actor.AGENT)
    report.created.append(ask.pk)


def import_ticket(ticket: Ticket, report: ImportReport) -> None:
    origin = _DM_ORIGIN.search(ticket.issue_url)
    if origin is None:
        msg = f"ticket {ticket.pk} was not born from a direct message"
        raise LedgerError(msg)
    row = PendingChatInjection.objects.filter(channel=origin["channel"], slack_ts=origin["ts"]).first()
    message = OwnerAskMessage.objects.capture_pending_chat(row) if row is not None else None
    if message is None:
        msg = f"ticket {ticket.pk} has no direct message from a registered operator to import"
        raise LedgerError(msg)
    if message.ask_id is not None:
        message.ask.link_ticket(ticket)
        report.already_imported += 1
        return
    report.created.append(message.file(ticket=ticket, summary=f"the direct message that started ticket {ticket.pk}").pk)


@dataclass(slots=True)
class MarkdownReport:
    lines_read: int = 0
    entries_matched: int = 0
    unfiled: int = 0
    already_present: int = 0
    unrecognised: int = 0


def import_markdown(path: Path, day: dt.date, owner: Operator, *, dry_run: bool = False) -> MarkdownReport:
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"cannot read markdown ledger: {exc}"
        raise LedgerError(msg) from exc
    report = MarkdownReport(lines_read=len(lines))
    seen: set[str] = set()
    with transaction.atomic():
        for number, line in enumerate(lines, start=1):
            entry = parse_line(line)
            if entry is None:
                report.unrecognised += names_owner(line)
                continue
            if entry.captured_at.date() != day:
                continue
            report.entries_matched += 1
            key = entry.durable_key
            if key in seen or OwnerAskMessage.objects.filter(durable_key=key).exists():
                report.already_present += 1
            elif not dry_run:
                OwnerAskMessage.objects.capture(
                    fingerprint=fingerprint_of(entry.quote),
                    source=AskSource.IMPORT,
                    durable_key=key,
                    asker=owner,
                    origin=Origin(captured_at=entry.captured_at, source_ref=f"{path}#L{number}"),
                )
                report.unfiled += 1
            seen.add(key)
    return report
