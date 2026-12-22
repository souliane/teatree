"""The one metrics read: the counters and the transport per pair."""

from datetime import UTC, datetime, timedelta
from unittest.mock import patch

from django.test import TestCase, override_settings

from teatree.core.intake.forge_ingest_counting import INGEST_COUNTERS
from teatree.core.intake.forge_ingest_metrics import ForgeIngestMetrics
from teatree.core.intake.forge_transport import Transport, transport_for
from teatree.core.models import ForgeIngestCounter, GitHubAppInstallation, GitHubAppRepository, IncomingEvent
from teatree.core.views._gitlab_record import gitlab_ingestion_record
from teatree.core.views._webhook_persistence import ingest

NOW = datetime(2026, 10, 31, 12, 0, tzinfo=UTC)


class MetricsTestCase(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("django.utils.timezone.now", return_value=NOW))
        self.keys = 0

    def row(self, **fields: object) -> IncomingEvent:
        self.keys += 1
        defaults: dict[str, object] = {
            "source": "gitlab",
            "event_name": "merge_request",
            "origin": "webhook",
            "signer": "repository-101",
            "repo_key": "gitlab:101",
            "occurred_at": NOW,
            "received_at": NOW,
            "idempotency_key": f"gitlab:m-{self.keys}",
        }
        return IncomingEvent.objects.create(**(defaults | fields))

    def read(self) -> ForgeIngestMetrics:
        return ForgeIngestMetrics.read()


class TestCounters(MetricsTestCase):
    def test_counters_are_the_last_day_summed_per_kind(self) -> None:
        ForgeIngestCounter.objects.add(window_start=NOW - timedelta(hours=30), kind="gitlab:received", count=100)
        ForgeIngestCounter.objects.add(window_start=NOW - timedelta(hours=1), kind="gitlab:received", count=4)
        ForgeIngestCounter.objects.add(window_start=NOW, kind="gitlab:refused:401", count=7)
        ForgeIngestCounter.objects.add(window_start=NOW, kind="gitlab:duplicate", count=2)

        assert self.read().counters == {"gitlab:received": 4, "gitlab:refused:401": 7, "gitlab:duplicate": 2}


class TestBacklogAndLatency(MetricsTestCase):
    def test_backlog_age_is_the_oldest_unprocessed_forge_row_including_a_cooldown(self) -> None:
        self.row(received_at=NOW - timedelta(minutes=20))
        self.row(received_at=NOW - timedelta(minutes=40), next_retry_at=NOW + timedelta(minutes=5))
        self.row(source="github", received_at=NOW - timedelta(minutes=50))
        self.row(source="slack", received_at=NOW - timedelta(hours=9))
        self.row(received_at=NOW - timedelta(hours=9), processed_at=NOW)
        self.row(received_at=NOW - timedelta(hours=11), dead_lettered_at=NOW)

        assert self.read().backlog_age_seconds == 50 * 60

    def test_there_is_no_backlog_age_without_a_pending_row(self) -> None:
        self.row(processed_at=NOW)
        self.row(dead_lettered_at=NOW)

        assert self.read().backlog_age_seconds is None

    def test_latency_is_actual_forge_processing_in_the_last_day_not_receipt_settlement_or_legacy_rows(self) -> None:
        self.row(received_at=NOW - timedelta(seconds=40), processed_at=NOW - timedelta(seconds=30))
        self.row(received_at=NOW - timedelta(seconds=100), processed_at=NOW - timedelta(seconds=70))
        self.row(received_at=NOW - timedelta(seconds=50), processed_at=NOW - timedelta(seconds=50))
        self.row(received_at=NOW - timedelta(days=3), processed_at=NOW - timedelta(days=3) + timedelta(hours=1))
        self.row(source="slack", received_at=NOW - timedelta(hours=3), processed_at=NOW)
        self.row(source="github", received_at=NOW - timedelta(seconds=60), processed_at=NOW - timedelta(seconds=40))

        metrics = self.read()

        assert metrics.handled == 3
        assert (metrics.latency_avg_seconds, metrics.latency_max_seconds) == (20.0, 30.0)

    def test_no_handled_row_means_no_latency(self) -> None:
        metrics = self.read()

        assert (metrics.handled, metrics.latency_avg_seconds, metrics.latency_max_seconds) == (0, None, None)

    def test_metrics_are_bounded_aggregates_not_one_read_per_event(self) -> None:
        for _ in range(30):
            self.row(received_at=NOW - timedelta(minutes=20))

        # Seven single aggregates, two of them the GitHub App's own.
        with self.assertNumQueries(7):
            metrics = self.read()

        assert metrics.backlog_age_seconds == 20 * 60


class TestDeadLetters(MetricsTestCase):
    def test_dead_letters_count_forge_rows_per_forge_and_no_other_source_or_still_retrying_row(self) -> None:
        self.row(dead_lettered_at=NOW)
        self.row(dead_lettered_at=NOW)
        self.row(source="slack", dead_lettered_at=NOW)
        self.row(source="github", dead_lettered_at=NOW)
        self.row(attempts=2, next_retry_at=NOW + timedelta(minutes=1))
        self.row()

        metrics = self.read()

        assert (metrics.dead_letters, metrics.dead_letters_by_forge) == (3, {"github": 1, "gitlab": 2})


class TestGitHubAppReach(MetricsTestCase):
    def test_it_counts_repositories_awaiting_confirmation_and_suspended_installations(self) -> None:
        live = GitHubAppInstallation.objects.create(app_id=1, installation_id=11, account_login="example-org")
        held = GitHubAppInstallation.objects.create(app_id=1, installation_id=12, suspended_at=NOW)
        live.add_pending([101, 102])
        held.add_pending([103])
        GitHubAppRepository.objects.filter(repo_id=102).update(confirmed=True)

        metrics = self.read()

        assert (metrics.pending_app_repositories, metrics.suspended_installations) == (2, 1)


class TestTransports(MetricsTestCase):
    def test_a_pair_that_only_polling_saw_names_no_transport(self) -> None:
        self.row(origin="poll", signer="")

        assert self.read().transports == ()

    def test_it_serialises_to_plain_json_values(self) -> None:
        ForgeIngestCounter.objects.add(window_start=NOW, kind="gitlab:101:merge_request", count=1)

        payload = self.read().to_dict()

        assert payload["transports"] == [
            {"repo_key": "gitlab:101", "event_name": "merge_request", "transport": "webhook"}
        ]
        assert isinstance(payload["counters"], dict)
        assert set(payload) == {
            "counters",
            "transports",
            "backlog_age_seconds",
            "handled",
            "latency_avg_seconds",
            "latency_max_seconds",
            "dead_letters",
            "dead_letters_by_forge",
            "pending_app_repositories",
            "suspended_installations",
        }


@override_settings(FACTORY_HANDLE_EVENTS_IN_PROCESS=False)
class TestGitLabTransport(MetricsTestCase):
    def setUp(self) -> None:
        super().setUp()
        INGEST_COUNTERS.reset()
        self.addCleanup(INGEST_COUNTERS.reset)

    def deliver(self, kind: str, project_id: int, *, origin: str = IncomingEvent.Origin.RELAY) -> None:
        payload = {"object_kind": kind, "project": {"id": project_id, "path_with_namespace": f"team/p{project_id}"}}
        ingest(
            gitlab_ingestion_record(
                payload, delivery_id=f"d-{kind}-{project_id}-{origin}", event_header="", origin=origin, occurred_at=None
            )
        )

    def test_a_pair_a_delivery_proved_reads_webhook_and_one_only_a_poll_saw_reads_nothing(self) -> None:
        self.deliver("push", 101)
        self.deliver("issue", 202)
        self.deliver("note", 303, origin=IncomingEvent.Origin.POLL)

        readings = {(t.repo_key, t.event_name): t.transport for t in self.read().transports}

        assert readings == {("gitlab:101", "push"): "webhook", ("gitlab:202", "issue"): "webhook"}
        assert transport_for("gitlab:101", "push") is Transport.WEBHOOK
        assert transport_for("gitlab:101", "note") is Transport.POLLING

    def test_evidence_older_than_the_window_leaves_the_pair_on_polling(self) -> None:
        ForgeIngestCounter.objects.add(window_start=NOW - timedelta(days=9), kind="gitlab:101:push", count=3)

        assert transport_for("gitlab:101", "push") is Transport.POLLING
        assert self.read().transports == ()
