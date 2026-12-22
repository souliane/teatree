"""Scanner that pulls GitLab group-webhook events from a Pub/Sub subscription into ``IncomingEvent``.

The relay publishes each verified delivery as one message: the raw GitLab body as data, with
``webhook-id`` and ``X-Gitlab-Event`` attributes, and ``body-omitted`` when the body was too
large to carry. A message is acknowledged only after it was handled or stored, so a crash or a store
failure redelivers it and the change key (``gitlab:<webhook-id>`` when the change names none) drops the repeat.

A subscription is listened to from the moment the setting last switched to it, or from its first pull here
when no switch is recorded: a message published earlier is acknowledged and dropped, so enabling it never
replays the retained backlog. ``gitlab_ingestion_record`` is the one builder of the record, shared with the
replay polls.
"""

import json
import logging
import os
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime
from hashlib import sha256
from pathlib import Path

from django.conf import settings
from django.db import DatabaseError
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from teatree.backends.pubsub import PubsubMessage, PubsubSubscription, PubsubTokenSource
from teatree.config.enums import SettingChangeAction
from teatree.config.settings_loop_owned import GITLAB_EVENTS_SUBSCRIPTION
from teatree.core.intake.forge_ingest_counting import count_ingest
from teatree.core.models import ConfigSettingChange, IncomingEvent
from teatree.core.models.config_setting import GLOBAL_SCOPE
from teatree.core.views._gitlab_record import gitlab_ingestion_record
from teatree.core.views._webhook_persistence import IngestionRecord, persist_incoming_event
from teatree.loop.scanners.base import ScannerError, ScannerErrorClass, ScanSignal

logger = logging.getLogger(__name__)

PULL_BATCH = 50
MAX_PULLS_PER_TICK = 5
#: Pulls of nothing but backlog cost one read and one acknowledge each, so a tick may make more of them.
MAX_BACKLOG_PULLS_PER_TICK = 40
#: No pull starts once this much of the tick is spent, whatever is still queued.
TICK_BUDGET_SECONDS = 20
DEAD_LETTER_DATA_BYTES = 2048
_SWITCHING_ACTIONS = (SettingChangeAction.SET, SettingChangeAction.SEED)


def _watermark_file(subscription: str) -> Path:
    return Path(settings.GITLAB_EVENTS_WATERMARK_DIR) / f"{sha256(subscription.encode()).hexdigest()}.json"


def record_events_not_before(subscription: str, moment: datetime) -> None:
    path = _watermark_file(subscription)
    path.parent.mkdir(parents=True, exist_ok=True)
    # Unique per writer: two processes on their first pull each replace the mark whole, never each other's temp.
    incoming = path.with_name(f"{path.stem}.{os.getpid()}.{secrets.token_hex(8)}.tmp")
    try:
        incoming.write_text(
            json.dumps({"subscription": subscription, "not_before": moment.isoformat()}), encoding="utf-8"
        )
        incoming.replace(path)
    finally:
        incoming.unlink(missing_ok=True)


def _switched_on_at(subscription: str) -> datetime | None:
    change = (
        ConfigSettingChange.objects.filter(
            key=GITLAB_EVENTS_SUBSCRIPTION, scope=GLOBAL_SCOPE, action__in=_SWITCHING_ACTIONS, new_value=subscription
        )
        .exclude(old_value=subscription)
        .order_by("-changed_at", "-pk")
        .first()
    )
    # Whole seconds, as publish times are: a message of the enabling second is kept.
    return change.changed_at.replace(microsecond=0) if change is not None else None


def events_not_before(subscription: str) -> datetime | None:
    """The later of the recorded mark and the last switch to *subscription*; None when the mark cannot be read.

    A mark that cannot be written raises, so the scan fails rather than drop a backlog it has no mark for.
    """
    try:
        recorded = parse_datetime(json.loads(_watermark_file(subscription).read_text(encoding="utf-8"))["not_before"])
    except FileNotFoundError:
        recorded = None
    except (OSError, ValueError, KeyError, TypeError):
        logger.warning("gitlab events: the not-before mark of %s is unreadable, nothing is dropped", subscription)
        return None
    else:
        if recorded is None or not timezone.is_aware(recorded):
            return None
    switched_on = _switched_on_at(subscription)
    if recorded is not None and (switched_on is None or switched_on <= recorded):
        return recorded
    moment = switched_on or timezone.now().replace(microsecond=0)
    record_events_not_before(subscription, moment)
    return moment


def _publish_time(message: PubsubMessage) -> datetime | None:
    try:
        parsed = parse_datetime(message.publish_time)
    except (ValueError, OverflowError):
        return None
    return parsed if parsed is not None and timezone.is_aware(parsed) else None


def _record_for(message: PubsubMessage) -> IngestionRecord:
    webhook_id = message.attributes.get("webhook-id", "")
    if not webhook_id:
        return _dead_letter(message, "message without webhook-id")
    payload: dict = {}
    if message.attributes.get("body-omitted") != "true":
        try:
            payload = json.loads(message.data)
        except ValueError:
            return _dead_letter(message, "message data is not JSON")
        if not isinstance(payload, dict):
            return _dead_letter(message, "message data is not a JSON object")
    return gitlab_ingestion_record(
        payload,
        delivery_id=webhook_id,
        event_header=message.attributes.get("X-Gitlab-Event", ""),
        origin=IncomingEvent.Origin.RELAY,
        occurred_at=_publish_time(message),
    )


def _dead_letter(message: PubsubMessage, reason: str) -> IngestionRecord:
    logger.warning("gitlab events: message %s stored as dead letter (%s)", message.message_id, reason)
    return IngestionRecord(
        source=IncomingEvent.Source.GITLAB,
        idempotency_key=f"gitlab:pubsub:{message.message_id}",
        payload_json={
            "attributes": message.attributes,
            "data": message.data[:DEAD_LETTER_DATA_BYTES].decode(errors="replace"),
            "publish_time": message.publish_time,
        },
        dead_letter_reason=reason,
    )


def _is_backlog(message: PubsubMessage, not_before: datetime | None) -> bool:
    published = _publish_time(message)
    if not_before is None or published is None or published >= not_before:
        return False
    count_ingest("gitlab:backlog_dropped")
    return True


@dataclass(slots=True)
class _Stored:
    ack_ids: list[str]
    new: int = 0
    dead_lettered: int = 0
    first_failure: str = ""


@dataclass(slots=True)
class GitLabEventsScanner:
    subscription: str
    token_source: PubsubTokenSource | None = None
    name: str = "gitlab_events"
    clock: Callable[[], float] = time.monotonic

    def scan(self) -> list[ScanSignal]:
        if self.token_source is None:
            raise ScannerError(
                scanner=self.name, error_class=ScannerErrorClass.AUTH, detail="no Pub/Sub token source on this overlay"
            )
        pubsub = PubsubSubscription(self.subscription, scanner=self.name, token_source=self.token_source)
        not_before = events_not_before(self.subscription)
        deadline = self.clock() + TICK_BUDGET_SECONDS
        pulled = new = dropped = handled_pulls = backlog_pulls = 0
        while (
            handled_pulls < MAX_PULLS_PER_TICK
            and backlog_pulls < MAX_BACKLOG_PULLS_PER_TICK
            and self.clock() < deadline
        ):
            pull = pubsub.pull(PULL_BATCH)
            backlog = [message.ack_id for message in pull if _is_backlog(message, not_before)]
            messages = [message for message in pull if message.ack_id not in backlog]
            stored = self._store(messages)
            pubsub.acknowledge([*backlog, *stored.ack_ids])
            handled_pulls += bool(messages)
            backlog_pulls += not messages
            dropped += len(backlog)
            pulled += len(messages)
            new += stored.new
            if stored.first_failure:
                raise ScannerError(
                    scanner=self.name,
                    error_class=ScannerErrorClass.UNKNOWN,
                    detail=f"store failed for {stored.first_failure}, not acknowledged",
                )
            if messages and stored.dead_lettered == len(messages):
                raise ScannerError(
                    scanner=self.name,
                    error_class=ScannerErrorClass.UNKNOWN,
                    detail=f"all {len(messages)} messages of a pull were dead-lettered (relay contract changed?)",
                )
            if not pull:
                break
        if pulled:
            logger.info("gitlab events: pulled %d, stored %d, duplicates %d", pulled, new, pulled - new)
        if dropped:
            logger.info("gitlab events: acknowledged and dropped %d published before %s", dropped, not_before)
        return []

    @staticmethod
    def _store(messages: list[PubsubMessage]) -> _Stored:
        stored = _Stored(ack_ids=[])
        for message in messages:
            record = _record_for(message)
            try:
                is_new = persist_incoming_event(record)
            except DatabaseError as exc:
                logger.warning(
                    "gitlab events: store failed for %s, not acknowledged", record.idempotency_key, exc_info=True
                )
                stored.first_failure = stored.first_failure or f"{record.idempotency_key} ({type(exc).__name__})"
                continue
            stored.ack_ids.append(message.ack_id)
            stored.new += is_new
            stored.dead_lettered += bool(record.dead_letter_reason)
        return stored
