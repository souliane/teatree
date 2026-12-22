"""Atomic ingest of normalized inbound records with duplicate suppression."""

import logging
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime
from enum import StrEnum
from functools import partial
from typing import Protocol, TextIO, TypedDict

from django.conf import settings
from django.db import DataError, IntegrityError, OperationalError, transaction
from django.http import HttpResponse
from django.utils import timezone

from teatree.core.intake.forge_ingest_counting import arrival_kind, count_ingest, transport_kind
from teatree.core.intake.unstored_events import is_never_stored
from teatree.core.managers_inbound import REPLAY_WINDOW, WEBHOOK_RECEIVER_SOURCES
from teatree.core.modelkit.db_retry import is_connection_failure, is_transient_lock_error
from teatree.core.models import IncomingEvent
from teatree.core.models.provenance import Provenance, classify_provenance
from teatree.core.views import _webhook_spool
from teatree.utils.forge import FORGES

logger = logging.getLogger(__name__)

DRAIN_LIMIT = 200


class IngestOutcome(StrEnum):
    NEW = "new"
    DUPLICATE = "duplicate"
    SIGNALLED = "signalled"


@dataclass(slots=True)
class IngestionRecord:
    source: str
    idempotency_key: str
    actor: str = ""
    channel_ref: str = ""
    thread_ref: str = ""
    body: str = ""
    payload_json: dict = field(default_factory=dict)
    dead_letter_reason: str = ""
    settled: bool = False
    event_name: str = ""
    signer: str = ""
    origin: str = ""
    repo_key: str = ""
    action: str = ""
    occurred_at: datetime | None = None

    def row_fields(self, moment: datetime, *, settled: bool, outcome: str) -> "_RowFields":
        trim = IncomingEvent.objects.is_settled_forge(
            self.source, settled=settled, dead_lettered=bool(self.dead_letter_reason)
        )
        return {
            "source": self.source,
            "signer": self.signer,
            "origin": self.origin,
            "repo_key": self.repo_key,
            "action": self.action,
            "occurred_at": self.occurred_at or moment,
            "occurred_at_unknown": self.occurred_at is None,
            "received_at": moment,
            "actor": self.actor,
            "channel_ref": self.channel_ref,
            "thread_ref": self.thread_ref,
            "body": "" if trim else self.body,
            "payload_json": {} if trim else self.payload_json or {},
            "idempotency_key": self.idempotency_key,
            "event_name": self.event_name,
            # Provenance is stamped ONCE here from (source, actor) — the producers need no change.
            "provenance": classify_provenance(self.source, self.actor),
            "last_error": self.dead_letter_reason,
            "dead_lettered_at": moment if self.dead_letter_reason else None,
            "processed_at": moment if settled else None,
            "outcome": outcome,
        }


class IngestDispatch(Protocol):
    def handles(self, record: "IngestionRecord") -> bool: ...

    def process(self, event: IncomingEvent) -> bool:
        """Run the reactions of a stored row now; True once they went through and the row is settled."""
        ...

    def wake(self, event_pk: int) -> None: ...

    def signal(self, event: IncomingEvent) -> None:
        """Run the reactions of an event that is never stored, once, with nothing but the database."""
        ...


@dataclass
class _IngestSeam:
    dispatch: IngestDispatch | None = None


_INGEST = _IngestSeam()


def set_ingest_dispatch(dispatch: IngestDispatch | None) -> None:
    _INGEST.dispatch = dispatch


#: Fewest seconds between two wakes of one loop, so a burst of forge events brings its tick forward once.
MIN_WAKE_INTERVAL_SECONDS = 30.0


class LoopWaker(Protocol):
    def __call__(self, loop: str) -> None: ...


def _no_waker(loop: str) -> None:
    del loop


@dataclass
class _WakeSeam:
    waker: LoopWaker = _no_waker
    clock: Callable[[], float] = time.monotonic
    last_wake: dict[str, float] = field(default_factory=dict)


_WAKE = _WakeSeam()


def reset_wake_floor() -> None:
    _WAKE.last_wake.clear()


def set_loop_waker(waker: LoopWaker | None) -> None:
    _WAKE.waker = waker or _no_waker
    reset_wake_floor()


def wake_loop(loop: str) -> None:
    now = _WAKE.clock()
    last = _WAKE.last_wake.get(loop)
    if last is not None and now - last < MIN_WAKE_INTERVAL_SECONDS:
        return
    _WAKE.last_wake[loop] = now
    _WAKE.waker(loop)


def _handling_dispatch(record: IngestionRecord) -> IngestDispatch | None:
    dispatch = _INGEST.dispatch
    if dispatch is None or record.dead_letter_reason or not dispatch.handles(record):
        return None
    return dispatch


def _is_replay(record: IngestionRecord, moment: datetime) -> bool:
    return (
        record.origin == IncomingEvent.Origin.WEBHOOK
        and record.occurred_at is not None
        and record.occurred_at < moment - REPLAY_WINDOW
    )


def _wake_after_commit(dispatch: IngestDispatch, event_pk: int) -> None:
    try:
        dispatch.wake(event_pk)
    except Exception:
        logger.warning(
            "wake for incoming event %s not enqueued; the scanner drain will handle it", event_pk, exc_info=True
        )


def _is_polled(record: IngestionRecord) -> bool:
    return record.origin == IncomingEvent.Origin.POLL


def _is_ordinary(record: IngestionRecord) -> bool:
    """A delivery handled at once when it can be; a polled change is always stored, never handled inside its poll."""
    return record.source in WEBHOOK_RECEIVER_SOURCES and not record.dead_letter_reason and not _is_polled(record)


class _RowFields(TypedDict):
    """The columns one ingested record fills on an ``IncomingEvent`` row."""

    source: str
    signer: str
    origin: str
    repo_key: str
    action: str
    occurred_at: datetime
    occurred_at_unknown: bool
    received_at: datetime
    actor: str
    channel_ref: str
    thread_ref: str
    body: str
    payload_json: dict
    idempotency_key: str
    event_name: str
    provenance: Provenance
    last_error: str
    dead_lettered_at: datetime | None
    processed_at: datetime | None
    outcome: str


def _handled_in_process(record: IngestionRecord) -> bool:
    return _is_ordinary(record) and getattr(settings, "FACTORY_HANDLE_EVENTS_IN_PROCESS", True)


def _handle_in_process(handling: IngestDispatch, event: IncomingEvent) -> None:
    try:
        handled = handling.process(event)
    except Exception:
        logger.exception("%s could not be handled at once, left to the drain", event.idempotency_key)
        return
    if handled:
        count_ingest(f"{event.source}:handled")


def _settled_outcome(record: IngestionRecord, handling: IngestDispatch | None, *, replayed: bool) -> str:
    if replayed:
        return IncomingEvent.Outcome.REPLAYED
    return IncomingEvent.Outcome.NO_HANDLER if handling is None and record.settled else ""


def _is_forge_arrival(record: IngestionRecord) -> bool:
    """A poll, a malformed message and a probe naming no project prove no hook works; a delivery that names one does."""
    return (
        record.source in FORGES
        and bool(record.channel_ref)
        and not record.dead_letter_reason
        and not _is_polled(record)
    )


class _TakenOver(TypedDict, total=False):
    """What a forge's own delivery brings to the row a poll of the same change stored first."""

    origin: str
    signer: str
    actor: str
    provenance: Provenance
    payload_json: dict
    body: str
    occurred_at: datetime
    processed_at: datetime | None
    outcome: str
    attempts: int
    next_retry_at: datetime | None
    last_error: str
    dead_lettered_at: datetime | None


def _taken_over(record: IngestionRecord, moment: datetime, handling: IngestDispatch | None) -> bool:
    """A better-trusted record of a change a poll stored first takes its row, never the other way round."""
    if not (origins := IncomingEvent.origins_below(record.origin)):
        return False
    row = record.row_fields(moment, settled=False, outcome="")
    fields = _TakenOver(
        origin=row["origin"],
        signer=row["signer"],
        actor=row["actor"],
        provenance=row["provenance"],
        payload_json=row["payload_json"],
        body=row["body"],
        occurred_at=row["occurred_at"],
    )
    if handling is not None:
        # Handled afresh with the delivery's facts; the reactions it already ran stay recorded and do not run again.
        fields.update(processed_at=None, outcome="", attempts=0, next_retry_at=None, last_error=row["last_error"])
        fields.update(dead_lettered_at=row["dead_lettered_at"])
    with transaction.atomic():
        if (taken := IncomingEvent.objects.take_over(record.idempotency_key, origins, fields)) is None:
            return False
        if handling is not None:
            transaction.on_commit(partial(_wake_after_commit, handling, taken))
    logger.info("%s: a %s delivery took over the row a poll stored", record.idempotency_key, record.origin)
    return True


def ingest(record: IngestionRecord) -> IngestOutcome:
    """The single entry every inbound flow passes through, a poll included: one row, handled now or woken."""
    outcome = _ingest(record)
    if not _is_polled(record):
        count_ingest(f"{record.source}:received")
        if outcome is IngestOutcome.DUPLICATE:
            count_ingest(f"{record.source}:duplicate")
    if _is_forge_arrival(record):
        count_ingest(arrival_kind(record.source, record.channel_ref))
        if record.repo_key and record.event_name:
            count_ingest(transport_kind(record.repo_key, record.event_name))
    return outcome


def _signal(record: IngestionRecord, moment: datetime, handling: IngestDispatch | None) -> IngestOutcome:
    if record.dead_letter_reason:
        logger.warning("%s not signalled: %s", record.idempotency_key, record.dead_letter_reason)
        count_ingest(f"{record.source}:dropped")
    elif handling is None or _is_replay(record, moment):
        if not _is_polled(record):
            count_ingest(f"{record.source}:{'no_handler' if handling is None else 'replayed'}")
    else:
        try:
            handling.signal(IncomingEvent(**record.row_fields(moment, settled=False, outcome="")))
        except Exception:
            logger.exception("%s could not be signalled, left to its poll", record.idempotency_key)
    return IngestOutcome.SIGNALLED


def _ingest(record: IngestionRecord) -> IngestOutcome:
    moment = timezone.now()
    handling = _handling_dispatch(record)
    if is_never_stored(record.source, record.event_name):
        return _signal(record, moment, handling)
    replayed = handling is not None and _is_replay(record, moment)
    if replayed:
        handling = None
    settled = replayed or (record.settled and handling is None)
    outcome = _settled_outcome(record, handling, replayed=replayed) if settled else ""
    in_process = handling is not None and _handled_in_process(record)
    try:
        with transaction.atomic():
            event = IncomingEvent.objects.create(**record.row_fields(moment, settled=settled, outcome=outcome))
            if handling is not None and not in_process:
                transaction.on_commit(partial(_wake_after_commit, handling, event.pk))
    except IntegrityError:
        if _taken_over(record, moment, handling):
            return IngestOutcome.NEW
        logger.debug("%s already ingested — replay suppressed", record.idempotency_key)
        return IngestOutcome.DUPLICATE
    if handling is not None:
        if in_process:
            _handle_in_process(handling, event)
    elif _is_ordinary(record):
        count_ingest(f"{record.source}:{'replayed' if replayed else 'no_handler'}")
    return IngestOutcome.NEW


class ReplayRefusedError(Exception):
    """A stored delivery that has nothing left to re-run."""


def replay(event: IncomingEvent) -> None:
    """Hand a stored delivery back to the consumer ingest woke for it; finished reactions do not run again."""
    if event.processed_at is not None:
        msg = "it was handled already"
        raise ReplayRefusedError(msg)
    if event.dead_lettered_at is not None and not event.attempts:
        msg = "it was dead-lettered on receipt, so no handler failed on it"
        raise ReplayRefusedError(msg)
    event.rearm()
    if (dispatch := _INGEST.dispatch) is not None:
        transaction.on_commit(partial(_wake_after_commit, dispatch, event.pk))


def persist_incoming_event(record: IngestionRecord) -> bool:
    return ingest(record) is IngestOutcome.NEW


def _record_to_json(record: IngestionRecord) -> dict:
    data = asdict(record)
    data["occurred_at"] = record.occurred_at.isoformat() if record.occurred_at else None
    return data


_OPTIONAL_TEXT_FIELDS = (
    "actor",
    "channel_ref",
    "thread_ref",
    "body",
    "dead_letter_reason",
    "event_name",
    "signer",
    "origin",
    "repo_key",
    "action",
)
_SPOOLED_FIELDS = frozenset(
    {"source", "idempotency_key", "payload_json", "settled", "occurred_at", *_OPTIONAL_TEXT_FIELDS}
)


def _spooled_text(data: dict, name: str) -> str:
    value = data.get(name, "")
    if not isinstance(value, str):
        msg = f"spooled field {name} is not text"
        raise TypeError(msg)
    return value


def _read_spooled_record(handle: TextIO) -> IngestionRecord:
    data = _webhook_spool.load(handle)
    if unknown := data.keys() - _SPOOLED_FIELDS:
        msg = f"unknown spooled fields {sorted(unknown)}"
        raise TypeError(msg)
    payload, settled, occurred_at = data.get("payload_json", {}), data.get("settled", False), data.get("occurred_at")
    if not isinstance(payload, dict) or not isinstance(settled, bool):
        msg = "spooled payload_json or settled has the wrong type"
        raise TypeError(msg)
    record = IngestionRecord(
        source=_spooled_text(data, "source"),
        idempotency_key=_spooled_text(data, "idempotency_key"),
        payload_json=payload,
        settled=settled,
        occurred_at=datetime.fromisoformat(occurred_at) if isinstance(occurred_at, str) else None,
    )
    if not (record.source and record.idempotency_key):
        msg = "a spooled record needs a source and an idempotency key"
        raise ValueError(msg)
    for name in _OPTIONAL_TEXT_FIELDS:
        setattr(record, name, _spooled_text(data, name))
    return record


def _spooled_or_refused(record: IngestionRecord) -> HttpResponse:
    key = record.idempotency_key
    if _webhook_spool.spool(key, _record_to_json(record), read_existing=_read_spooled_record):
        logger.warning(
            "%s not stored: the database is locked or unreachable, spooled for the worker, answered 202", key
        )
        count_ingest(f"{record.source}:spooled", may_flush=False)
        return HttpResponse(status=202)
    logger.error("%s not stored: the database is locked or unreachable and the spool is unwritable, answered 503", key)
    count_ingest(f"{record.source}:refused:503", may_flush=False)
    return HttpResponse(status=503)


def _quarantine_outcome(handle: TextIO) -> str:
    return "quarantined" if _webhook_spool.finish(handle, quarantine=True) else "quarantine incomplete"


def _ingest_spooled(handle: TextIO) -> bool:
    try:
        record = _read_spooled_record(handle)
    except OSError:
        logger.exception("spooled webhook %s could not be read, left for the next tick", handle.name)
        return False
    except (TypeError, ValueError):
        logger.exception("spooled webhook %s is unreadable, %s", handle.name, _quarantine_outcome(handle))
        return False
    try:
        ingest(record)
    except (ValueError, TypeError, IntegrityError, DataError):
        logger.exception("spooled webhook %s failed ingestion, %s", handle.name, _quarantine_outcome(handle))
        return False
    return _webhook_spool.finish(handle)


def drain_spool(limit: int = DRAIN_LIMIT) -> int:
    """Ingest the spooled deliveries oldest first; returns how many files left the queue.

    A file leaves only after ``ingest`` recorded it (or found it already recorded), so a still-locked DB keeps
    the rest queued for the next tick, a malformed file is set aside, and a file one drainer cannot read, move
    or remove never stops the others or discards a valid record. Only an error about that one record
    (``ValueError``, ``TypeError``, ``IntegrityError``, ``DataError``) quarantines its file. Any other error is
    systemic (a full or malformed database, a closed connection, an unexpected error in ``ingest``) and
    propagates with every file kept: these files are the only copy of a delivery the forge already acknowledged.
    """
    settled = 0
    try:
        for path in _webhook_spool.pending(limit):
            with _webhook_spool.open_queued(path) as handle:
                if handle is not None and _ingest_spooled(handle):
                    settled += 1
    except OperationalError as exc:
        if not (is_transient_lock_error(exc) or is_connection_failure(exc)):
            raise
        logger.info("webhook spool drain paused: the database is still locked or unreachable")
    return settled


def ingest_response(record: IngestionRecord) -> HttpResponse:
    try:
        ingest(record)
    except OperationalError as exc:
        if not (is_transient_lock_error(exc) or is_connection_failure(exc)):
            raise
        return _spooled_or_refused(record)
    return HttpResponse(status=200)
