"""Whether a session may stop: everything it still runs is recorded in the ledger, and no ask is left open."""

import json
import sys
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path

from teatree.ops.models.owner_ask import OwnerAsk, OwnerAskError, OwnerAskEvent
from teatree.ops.models.owner_ask_vocabulary import EventKind, RefKind
from teatree.owner_asks.links import links_of
from teatree.owner_asks.report import StatusDocument, is_accounted_for
from teatree.owner_asks.verify import ReadBackError, absolute, read_back


class FlushError(OwnerAskError):
    pass


class LocalKind(StrEnum):
    TASK = "task"
    SCRIPT = "script"
    TIMER = "timer"
    PEER = "peer"
    WATCHER = "watcher"

    @classmethod
    def _missing_(cls, value: object) -> "LocalKind":
        msg = f"unknown kind {value!r}: use {', '.join(cls)}"
        raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class LocalItem:
    kind: LocalKind
    ref: str

    def record_with(self) -> str:
        match self.kind:
            case LocalKind.PEER:
                return f"asks link <ask> --agent-id {self.ref}"
            case LocalKind.TASK:
                return f"asks evidence <ask> --kind task --ref {self.ref}"
            case LocalKind.SCRIPT:
                return f"asks evidence <ask> --kind file --ref {self.ref}"
            case _:
                return f'asks evidence <ask> --kind note --ref {self.ref} --observed "<how to stop it>"'


def read_manifest(file: str) -> list[LocalItem]:
    try:
        raw = Path(file).read_text(encoding="utf-8") if file else sys.stdin.read()
    except (OSError, UnicodeDecodeError) as exc:
        msg = f"cannot read the manifest: {exc}"
        raise FlushError(msg) from exc
    if not raw.strip():
        msg = 'no manifest: pass {"items": []} to say nothing runs locally'
        raise FlushError(msg)
    try:
        rows = json.loads(raw)["items"]
        return [_item(row) for row in rows]
    except (ValueError, KeyError, TypeError) as exc:
        msg = f'the manifest is {{"items": [{{"kind": ..., "ref": ...}}]}}: {exc}'
        raise FlushError(msg) from exc


def _item(row: dict[str, str]) -> LocalItem:
    kind, ref = LocalKind(row["kind"]), str(row["ref"]).strip()
    if not ref:
        msg = f"a {kind} item needs its ref"
        raise ValueError(msg)
    return LocalItem(kind, absolute(RefKind.FILE, ref) if kind is LocalKind.SCRIPT else ref)


def _records(asks: list[OwnerAsk]) -> dict[tuple[str, str], str]:
    events = OwnerAskEvent.objects.filter(ask__in=asks, kind__in=(EventKind.TRANSITION, EventKind.EVIDENCE))
    return {(event.ref_kind, event.ref): event.observed for event in events.exclude(ref="").order_by("pk")}


def _why_unrecorded(item: LocalItem, asks: list[OwnerAsk], records: dict[tuple[str, str], str]) -> str:
    match item.kind:
        case LocalKind.PEER:
            held = any(ask.agent_id == item.ref for ask in asks)
        case LocalKind.TASK:
            held = (RefKind.TASK, item.ref) in records or any(
                item.ref.isdecimal() and int(item.ref) in links_of(ask)["tasks"] for ask in asks
            )
        case LocalKind.SCRIPT:
            return _why_script_unrecorded(item, records)
        case _:
            held = (RefKind.NOTE, item.ref) in records
    return "" if held else "no open ask records it"


def _why_script_unrecorded(item: LocalItem, records: dict[tuple[str, str], str]) -> str:
    recorded = records.get((RefKind.FILE, item.ref))
    if recorded is None:
        return "no open ask records it"
    try:
        return "" if read_back(RefKind.FILE, item.ref) == recorded else "it reads back changed since it was recorded"
    except ReadBackError as exc:
        return str(exc)


def unrecorded(items: list[LocalItem]) -> list[str]:
    asks = list(OwnerAsk.objects.open())
    records = _records(asks)
    reasons = {item: _why_unrecorded(item, asks, records) for item in items}
    return [
        f"UNRECORDED {item.kind} {item.ref}: {reason}; record it with `{item.record_with()}`"
        for item, reason in reasons.items()
        if reason
    ]


@dataclass(frozen=True, slots=True)
class FlushVerdict:
    lines: list[str] = field(default_factory=list)
    refused: bool = False


def flush(manifest: str) -> FlushVerdict:
    items = read_manifest(manifest)
    lines = unrecorded(items)
    if lines:
        return FlushVerdict([*lines, f"NOT FLUSHED: {len(lines)} item(s) are not in the ledger"], refused=True)
    return FlushVerdict(
        [f"flushed: {len(items)} item(s), all in the ledger" if items else "flushed: nothing runs locally"]
    )


def done_check(document: StatusDocument, manifest: str) -> FlushVerdict:
    still_open = [ask for ask in document["asks"] if not is_accounted_for(ask)]
    open_lines = [f"NOT DONE: {len(still_open)} ask(s) still open"] if still_open else []
    if not manifest:
        note = "LOCAL WORK NOT CHECKED: pass --local-work <manifest> to count what the session still runs"
        return FlushVerdict([*open_lines, note], refused=bool(still_open))
    local = flush(manifest)
    return FlushVerdict([*open_lines, *local.lines], refused=bool(still_open) or local.refused)
