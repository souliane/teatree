"""A GitLab project whose events went quiet is a health warning; a delivery that names the project arms and clears it.

The deliveries go through the ingest the relay pull calls, the merge requests are real rows, and the signal is read through the
aggregator every tick reads.
"""

import hashlib
import json
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.test import TestCase

from teatree.core.factory.health_signal import HealthSignal
from teatree.core.factory.operational_health import collect_signals
from teatree.core.intake.forge_ingest_counting import INGEST_COUNTERS
from teatree.core.models import IncomingEvent, PullRequest, Ticket
from teatree.core.models.known_issue import KnownIssue
from teatree.core.views._gitlab_record import gitlab_ingestion_record
from teatree.core.views._webhook_persistence import ingest
from tests.factories import TicketFactory

SILENT = "gitlab-events:silent"
T0 = datetime(2026, 11, 25, 9, 0, tzinfo=UTC)
PROBE = b'{"object_kind": "smoke-probe"}'


def push(project: str) -> dict[str, object]:
    return {"object_kind": "push", "project": {"id": sum(map(ord, project)), "path_with_namespace": project}}


class Clock:
    seconds = 0.0

    def __call__(self) -> float:
        return self.seconds


class TestAGitLabProjectGoingQuiet(TestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        INGEST_COUNTERS.reset(now=self.clock)
        self.addCleanup(INGEST_COUNTERS.reset)

    def deliver(self, at: datetime, project: str = "org/repo", body: bytes = b"") -> None:
        self.clock.seconds += 61
        body = body or json.dumps(push(project)).encode()
        record = gitlab_ingestion_record(
            json.loads(body),
            delivery_id=hashlib.sha256(body).hexdigest()[:16],
            event_header="Push Hook",
            origin=IncomingEvent.Origin.RELAY,
            occurred_at=at,
        )
        with patch("django.utils.timezone.now", return_value=at):
            ingest(record)

    @staticmethod
    def open_merge_request(
        at: datetime, *, project: str = "org/repo", role: str = Ticket.Role.AUTHOR, host: str = "gitlab.com"
    ) -> PullRequest:
        number = PullRequest.objects.count() + 1
        path = f"{project}/-/merge_requests/{number}" if host == "gitlab.com" else f"{project}/pull/{number}"
        return PullRequest.objects.create(
            ticket=TicketFactory(role=role),
            create_verified_at=at,
            repo=project,
            iid=str(number),
            url=f"https://{host}/{path}",
        )

    @staticmethod
    def signals_at(moment: datetime) -> dict[str, HealthSignal]:
        with patch("django.utils.timezone.now", return_value=moment):
            return {signal.fingerprint: signal for signal in collect_signals().signals}

    def test_a_project_that_never_delivered_is_waited_on_from_the_start(self) -> None:
        merge_request = self.open_merge_request(T0)

        signal = self.signals_at(T0 + timedelta(minutes=20))[SILENT]

        assert (signal.evidence_url, "yet" in signal.summary) == (merge_request.url, True)

    def test_a_project_that_never_delivered_is_flagged_though_another_project_delivers(self) -> None:
        self.open_merge_request(T0 - timedelta(minutes=5), project="org/hooked")
        self.deliver(T0, "org/hooked")
        merge_request = self.open_merge_request(T0 + timedelta(minutes=10), project="org/product")

        assert self.signals_at(T0 + timedelta(hours=1))[SILENT].evidence_url == merge_request.url

    def test_it_warns_when_a_merge_request_opened_after_its_projects_last_delivery_heard_nothing_for_fifteen_minutes(
        self,
    ) -> None:
        self.deliver(T0)
        merge_request = self.open_merge_request(T0 + timedelta(minutes=10))

        signal = self.signals_at(T0 + timedelta(minutes=26))[SILENT]

        assert (signal.severity, signal.evidence_url) == (KnownIssue.Severity.WARNING, merge_request.url)

    def test_another_projects_deliveries_do_not_hide_it(self) -> None:
        self.deliver(T0, "org/quiet")
        self.open_merge_request(T0 + timedelta(minutes=10), project="org/quiet")
        self.open_merge_request(T0 + timedelta(minutes=5), project="org/busy")
        self.deliver(T0 + timedelta(minutes=20), "org/busy")

        assert SILENT in self.signals_at(T0 + timedelta(minutes=30))

    def test_it_does_not_warn_before_the_fifteen_minutes_are_up(self) -> None:
        self.deliver(T0)
        self.open_merge_request(T0 + timedelta(minutes=10))

        assert SILENT not in self.signals_at(T0 + timedelta(minutes=24))

    def test_a_later_delivery_for_the_project_clears_it(self) -> None:
        self.deliver(T0)
        self.open_merge_request(T0 + timedelta(minutes=10))
        assert SILENT in self.signals_at(T0 + timedelta(minutes=26))

        self.deliver(T0 + timedelta(minutes=27))

        assert SILENT not in self.signals_at(T0 + timedelta(minutes=28))

    def test_a_delivery_in_the_minute_after_the_merge_request_opened_counts_as_hearing_from_it(self) -> None:
        self.deliver(T0 + timedelta(minutes=10, seconds=30))
        self.open_merge_request(T0 + timedelta(minutes=10, seconds=20))

        assert SILENT not in self.signals_at(T0 + timedelta(minutes=40))

    def test_a_merge_request_the_factory_only_reviews_and_a_github_pull_request_are_not_waited_on(self) -> None:
        self.deliver(T0)
        self.open_merge_request(T0 + timedelta(minutes=10), role=Ticket.Role.REVIEWER)
        self.open_merge_request(T0 + timedelta(minutes=10), host="github.com")

        assert SILENT not in self.signals_at(T0 + timedelta(hours=1))

    def test_a_poll_and_a_probe_naming_no_project_are_no_delivery(self) -> None:
        polled = gitlab_ingestion_record(
            push("org/repo"),
            delivery_id="poll-1",
            event_header="Push Hook",
            origin=IncomingEvent.Origin.POLL,
            occurred_at=None,
        )
        with patch("django.utils.timezone.now", return_value=T0):
            ingest(polled)
        self.deliver(T0, body=PROBE)
        self.open_merge_request(T0 + timedelta(minutes=10))

        assert SILENT in self.signals_at(T0 + timedelta(hours=1))
