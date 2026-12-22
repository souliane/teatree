"""The GitLab event route as health signals: a project gone quiet, deliveries dead-lettered, deliveries left waiting.

Every project holding an own merge request has a hook. One that opened after the project's last delivery, or in a
project that never delivered, and heard nothing for a quarter of an hour says its route has stopped: the hook, the
relay and the subscription pull all end in the same silence.
A delivery whose handling kept failing sits dead-lettered until it is replayed, and one no loop took up for a quarter
of an hour says no loop is admitted to handle it.
"""

from collections.abc import Iterable
from datetime import datetime, timedelta

from django.utils import timezone

from teatree.core.factory.health_signal import HealthSignal, SignalCollection
from teatree.core.intake.forge_ingest_counting import FLUSH_INTERVAL_SECONDS, arrival_kind
from teatree.core.models import ForgeIngestCounter, IncomingEvent, PullRequest, Ticket
from teatree.core.models.known_issue import KnownIssue
from teatree.utils.url_slug import pr_ref_from_url

SILENT_AFTER = timedelta(minutes=15)
BACKLOG_WARNING = timedelta(minutes=15)
#: A counter row dates its minute and flushes once a window, so the delivery it stands for can be two windows newer.
RECORDED_LAG = timedelta(seconds=2 * FLUSH_INTERVAL_SECONDS)


def last_arrivals(projects: Iterable[str]) -> dict[str, datetime]:
    """When a delivery last arrived for each project path; a project that never delivered is absent."""
    kinds = {arrival_kind("gitlab", path): path for path in projects}
    return {kinds[kind]: arrived for kind, arrived in ForgeIngestCounter.objects.last_windows(kinds).items()}


def gitlab_events_signals() -> SignalCollection:
    return SignalCollection((*_silent_signals(), *_intake_signals()))


def _silent_signals() -> tuple[HealthSignal, ...]:
    own = list(
        PullRequest.objects.live()
        .filter(ticket__role=Ticket.Role.AUTHOR, create_verified_at__lte=timezone.now() - SILENT_AFTER)
        .order_by("create_verified_at")
        .values_list("url", "create_verified_at")
    )
    refs = {url: ref for url, _ in own if (ref := pr_ref_from_url(url)) is not None and ref.host_kind == "gitlab"}
    last = last_arrivals({ref.slug for ref in refs.values()})
    unheard = [
        (url, opened, arrived)
        for url, opened in own
        if url in refs and ((arrived := last.get(refs[url].slug)) is None or opened > arrived + RECORDED_LAG)
    ]
    if not unheard:
        return ()
    url, opened, arrived = unheard[0]
    since = "since " + arrived.isoformat(timespec="minutes") if arrived else "yet"
    more = f" (and {len(unheard) - 1} more)" if len(unheard) > 1 else ""
    return (
        HealthSignal(
            fingerprint="gitlab-events:silent",
            severity=KnownIssue.Severity.WARNING,
            kind="gitlab_events_silent",
            summary=(
                f"no GitLab event has arrived for the project of {url} {since}, "
                f"though it has been open since {opened:%H:%M} UTC{more}; "
                "the replay covers it meanwhile (check the project hook, the relay and the subscription pull)"
            ),
            evidence_url=url,
        ),
    )


def _intake_signals() -> tuple[HealthSignal, ...]:
    events = IncomingEvent.objects.filter(source=IncomingEvent.Source.GITLAB)
    signals = []
    if dead := events.dead_lettered().count():
        signals.append(
            HealthSignal(
                fingerprint="gitlab-events:dead-letters",
                severity=KnownIssue.Severity.WARNING,
                kind="gitlab_events_dead_lettered",
                summary=(
                    f"{dead} GitLab event(s) exhausted their retries and nothing acted on them; "
                    "list them with `t3 <overlay> events dead-letters`, replay one with `events replay <id>`"
                ),
            )
        )
    if (oldest := events.oldest_unsettled_at()) is not None and (waited := timezone.now() - oldest) > BACKLOG_WARNING:
        signals.append(
            HealthSignal(
                fingerprint="gitlab-events:backlog",
                severity=KnownIssue.Severity.WARNING,
                kind="gitlab_events_backlog",
                summary=(
                    f"the oldest unhandled GitLab event has waited {int(waited.total_seconds()) // 60}m; "
                    "no loop is admitted to handle it (check the active preset and the worker)"
                ),
            )
        )
    return tuple(signals)
