from dataclasses import dataclass
from datetime import timedelta
from typing import Self, TypedDict

from django.db.models import Avg, Count, DurationField, ExpressionWrapper, F, Max
from django.utils import timezone

from teatree.core.intake.forge_ingest_counting import transport_pair
from teatree.core.intake.forge_transport import proven_webhook_kinds, transport_for
from teatree.core.models import ForgeIngestCounter, GitHubAppInstallation, GitHubAppRepository, IncomingEvent
from teatree.utils.forge import FORGES

COUNTER_WINDOW = timedelta(hours=24)
_LATENCY = ExpressionWrapper(F("processed_at") - F("received_at"), output_field=DurationField())


@dataclass(frozen=True, slots=True)
class PairTransport:
    repo_key: str
    event_name: str
    transport: str


class PairTransportDict(TypedDict):
    repo_key: str
    event_name: str
    transport: str


class ForgeIngestMetricsDict(TypedDict):
    counters: dict[str, int]
    backlog_age_seconds: int | None
    handled: int
    latency_avg_seconds: float | None
    latency_max_seconds: float | None
    dead_letters: int
    dead_letters_by_forge: dict[str, int]
    transports: list[PairTransportDict]
    pending_app_repositories: int
    suspended_installations: int


@dataclass(frozen=True, slots=True)
class ForgeIngestMetrics:
    counters: dict[str, int]
    backlog_age_seconds: int | None
    handled: int
    latency_avg_seconds: float | None
    latency_max_seconds: float | None
    dead_letters: int
    dead_letters_by_forge: dict[str, int]
    transports: tuple[PairTransport, ...]
    pending_app_repositories: int
    suspended_installations: int

    @classmethod
    def read(cls) -> Self:
        now = timezone.now()
        events = IncomingEvent.objects.filter(source__in=FORGES)
        oldest = events.oldest_unsettled_at()
        latency = events.filter(processed_at__gt=F("received_at"), processed_at__gte=now - COUNTER_WINDOW).aggregate(
            handled=Count("pk"), avg=Avg(_LATENCY), worst=Max(_LATENCY)
        )
        dead = dict(events.dead_lettered().order_by().values_list("source").annotate(rows=Count("pk")))
        return cls(
            counters=ForgeIngestCounter.objects.counts_since(now - COUNTER_WINDOW),
            backlog_age_seconds=None if oldest is None else int((now - oldest).total_seconds()),
            handled=latency["handled"],
            latency_avg_seconds=_seconds(latency["avg"]),
            latency_max_seconds=_seconds(latency["worst"]),
            dead_letters=sum(dead.values()),
            dead_letters_by_forge=dead,
            transports=_transports(),
            pending_app_repositories=GitHubAppRepository.objects.filter(confirmed=False).count(),
            suspended_installations=GitHubAppInstallation.objects.filter(suspended_at__isnull=False).count(),
        )

    def to_dict(self) -> ForgeIngestMetricsDict:
        return {
            "counters": dict(self.counters),
            "backlog_age_seconds": self.backlog_age_seconds,
            "handled": self.handled,
            "latency_avg_seconds": self.latency_avg_seconds,
            "latency_max_seconds": self.latency_max_seconds,
            "dead_letters": self.dead_letters,
            "dead_letters_by_forge": dict(self.dead_letters_by_forge),
            "transports": [
                {"repo_key": pair.repo_key, "event_name": pair.event_name, "transport": pair.transport}
                for pair in self.transports
            ],
            "pending_app_repositories": self.pending_app_repositories,
            "suspended_installations": self.suspended_installations,
        }


def _seconds(span: timedelta | None) -> float | None:
    return None if span is None else span.total_seconds()


def _transports() -> tuple[PairTransport, ...]:
    proven = proven_webhook_kinds()
    pairs = {pair for kind in proven if (pair := transport_pair(kind)) is not None}
    return tuple(
        PairTransport(repo, event, transport_for(repo, event, proven=proven).value) for repo, event in sorted(pairs)
    )
