from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum

from django.db.models import Exists, Max, OuterRef, Value
from django.db.models.functions import Concat
from django.utils import timezone

from teatree.core.intake.forge_ingest_counting import TRANSPORT_KIND_PATTERN, transport_kind
from teatree.core.managers_inbound import REPLAY_WINDOW
from teatree.core.models import ForgeIngestCounter, IncomingEvent
from teatree.utils.forge import FORGES


class Transport(StrEnum):
    POLLING = "polling"
    WEBHOOK = "webhook"


@dataclass(frozen=True, slots=True)
class EventSource:
    repository: str
    event_name: str
    transport: Transport
    last_received: datetime


def proven_webhook_kinds() -> frozenset[str]:
    since = timezone.now() - REPLAY_WINDOW
    return frozenset(ForgeIngestCounter.objects.kinds_matching_since(TRANSPORT_KIND_PATTERN, since))


def transport_for(repo_key: str, event_name: str, *, proven: frozenset[str] | None = None) -> Transport:
    """Only a delivery of exactly this event type for this repository inside the window proves the webhook."""
    if repo_key.partition(":")[0] not in FORGES:
        return Transport.POLLING
    covered = transport_kind(repo_key, event_name) in (proven_webhook_kinds() if proven is None else proven)
    return Transport.WEBHOOK if covered else Transport.POLLING


def event_sources() -> tuple[EventSource, ...]:
    """Each forge repository and event type that reached the factory inside the window, by webhook or by a poll."""
    since = timezone.now() - REPLAY_WINDOW
    delivered = ForgeIngestCounter.objects.filter(
        kind=Concat(OuterRef("repo_key"), Value(":"), OuterRef("event_name")), window_start__gte=since
    )
    seen = list(
        IncomingEvent.objects.filter(source__in=FORGES, received_at__gte=since)
        .exclude(repo_key="")
        .exclude(event_name="")
        .values_list("repo_key", "event_name")
        .annotate(name=Max("channel_ref"), last=Max("received_at"), proven=Exists(delivered))
        .order_by("repo_key", "event_name")
    )
    proven = frozenset(transport_kind(repo_key, event_name) for repo_key, event_name, *_, webhook in seen if webhook)
    return tuple(
        EventSource(name or repo_key, event_name, transport_for(repo_key, event_name, proven=proven), last)
        for repo_key, event_name, name, last, _ in seen
    )
