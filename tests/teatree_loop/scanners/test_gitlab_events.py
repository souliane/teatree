"""GitLabEventsScanner: the consumer side of the GitLab group-webhook relay.

Only HTTP is faked (``tests/teatree_backends/_fake_pubsub.py``); the client, the scanner, the
store and the downstream drain run for real against the test database.
"""

import logging
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest
from django.test import TestCase

import teatree.core.overlay_loader as overlay_loader_mod
from teatree.config import get_effective_settings
from teatree.core.gates.merge_guard import MergeGuard
from teatree.core.intake.forge_ingest_counting import arrival_kind
from teatree.core.models import ConfigSetting, ForgeIngestCounter, IncomingEvent, Task
from teatree.core.views._webhook_persistence import persist_incoming_event
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.event_handler_types import EventHandler
from teatree.loop.scanners.event_reactions import router as event_reactions
from teatree.loop.scanners.gitlab_events import MAX_PULLS_PER_TICK, PULL_BATCH, GitLabEventsScanner
from teatree.loop.scanners.incoming_events import IncomingEventsScanner
from teatree.loops.inbox.loop import MINI_LOOP as INBOX_LOOP
from teatree.types import ScannerError, ScannerErrorClass
from tests._db_failure import database_failure
from tests._incoming_event_handlers import loop_row, preset_admitting, registry_of
from tests._overlay_hooks import hooked
from tests.teatree_backends._fake_pubsub import SUBSCRIPTION, FakePubsub, FakeTokenSource

PERSIST = "teatree.loop.scanners.gitlab_events.persist_incoming_event"


def _merge_request(*, iid: int = 7, title: str = "Add the thing", action: str = "open") -> dict[str, Any]:
    return {
        "object_kind": "merge_request",
        "user": {"username": "alice"},
        "project": {"id": 101, "path_with_namespace": "group/project"},
        "object_attributes": {"iid": iid, "title": title, "action": action},
    }


def _failing_store_for(key: str):
    def persist(record: Any) -> bool:
        if record.idempotency_key == key:
            raise database_failure()
        return persist_incoming_event(record)

    return persist


class _MrUrlOnlyReview:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def can_auto_merge(self, *, target_ref: str, thread_ref: str) -> MergeGuard:
        self.calls.append((target_ref, thread_ref))
        if target_ref.startswith("https://"):
            return MergeGuard.allow()
        return MergeGuard(allowed=False, escalate=True, reason=f"{target_ref} is not a merge request URL")


class GitLabEventsTestCase(TestCase):
    def setUp(self) -> None:
        self.pubsub = FakePubsub()
        self.enterContext(self.pubsub.installed())
        self.scanner = GitLabEventsScanner(subscription=SUBSCRIPTION, token_source=self.pubsub.token_source)

    def store_for_the_worker(self) -> None:
        """A process that cannot run handlers stores each merge request event as its hand-off record."""
        self.enterContext(self.settings(FACTORY_HANDLE_EVENTS_IN_PROCESS=False))
        handler = EventHandler(source="gitlab", event_name="merge_request", loop="review", handle=lambda _event: [])
        self.enterContext(registry_of(handler))


class TestStoringMessages(GitLabEventsTestCase):
    def test_a_relay_event_with_no_handler_leaves_one_settled_identity_row_and_is_counted(self) -> None:
        message = self.pubsub.publish_gitlab(_merge_request(), webhook_id="wh-trim")

        with registry_of(), patch.object(event_reactions, "REACTIONS", ()):
            self.scanner.scan()

        (row,) = IncomingEvent.objects.all()
        assert (row.idempotency_key, row.origin, row.event_name, row.action, row.outcome) == (
            "gitlab:wh-trim",
            IncomingEvent.Origin.RELAY,
            "merge_request",
            "open",
            IncomingEvent.Outcome.NO_HANDLER,
        )
        assert (row.processed_at is not None, row.body, row.payload_json) == (True, "", {})
        assert "gitlab:no_handler" in set(ForgeIngestCounter.objects.values_list("kind", flat=True))
        assert self.pubsub.acked_message_ids == [message]

    def test_a_skipped_pipeline_is_acknowledged_without_a_row_and_starts_no_task(self) -> None:
        pipeline = {
            "object_kind": "pipeline",
            "user": {"username": "alice"},
            "project": {"id": 101, "path_with_namespace": "group/project"},
            "object_attributes": {"id": 900, "sha": "a" * 40, "status": "skipped", "ref": "feature"},
            "merge_request": {"iid": 7},
        }
        message = self.pubsub.publish_gitlab(pipeline, webhook_id="wh-skipped", event="Pipeline Hook")

        self.scanner.scan()

        assert self.pubsub.acked_message_ids == [message]
        assert not IncomingEvent.objects.exists()
        assert not Task.objects.exists()

    def test_a_relay_delivery_naming_its_project_is_an_arrival_and_a_dead_letter_is_not(self) -> None:
        kind = arrival_kind("gitlab", "group/project")
        self.pubsub.publish(b"<html>gateway error</html>", {"webhook-id": "wh-bad"})
        with pytest.raises(ScannerError), registry_of():
            self.scanner.scan()
        assert ForgeIngestCounter.objects.last_windows([kind]) == {}

        self.pubsub.publish_gitlab(_merge_request(), webhook_id="wh-1")
        with registry_of():
            self.scanner.scan()

        assert set(ForgeIngestCounter.objects.last_windows([kind])) == {kind}

    def test_stores_each_message_keyed_on_its_webhook_id_and_acknowledges_it(self) -> None:
        self.store_for_the_worker()
        first = self.pubsub.publish_gitlab(_merge_request(iid=7), webhook_id="wh-1")
        second = self.pubsub.publish_gitlab(_merge_request(iid=8), webhook_id="wh-2")

        assert self.scanner.scan() == []

        event = IncomingEvent.objects.get(idempotency_key="gitlab:wh-1")
        assert (event.source, event.actor, event.channel_ref, event.thread_ref) == (
            IncomingEvent.Source.GITLAB,
            "alice",
            "group/project",
            "7",
        )
        assert (event.event_name, event.origin, event.repo_key, event.action, event.signer) == (
            "merge_request",
            "relay",
            "gitlab:101",
            "open",
            "",
        )
        assert (event.processed_at, event.occurred_at_unknown) == (None, False)
        assert event.occurred_at is not None
        assert IncomingEvent.objects.filter(idempotency_key="gitlab:wh-2").exists()
        assert self.pubsub.acked_message_ids == [first, second]

    def test_a_redelivered_webhook_id_is_one_row_and_both_deliveries_are_acknowledged(self) -> None:
        self.store_for_the_worker()
        self.pubsub.publish_gitlab(_merge_request(), webhook_id="wh-1")
        self.pubsub.publish_gitlab(_merge_request(), webhook_id="wh-1")
        self.pubsub.publish_gitlab(_merge_request(), webhook_id="wh-2")

        self.scanner.scan()

        assert IncomingEvent.objects.count() == 2
        assert len(self.pubsub.acked_message_ids) == 3

    def test_a_message_acknowledged_late_is_not_stored_twice_when_redelivered(self) -> None:
        self.store_for_the_worker()
        self.pubsub.publish_gitlab(_merge_request(), webhook_id="wh-1")
        self.pubsub.ack_status = 503
        with pytest.raises(ScannerError):
            self.scanner.scan()
        assert IncomingEvent.objects.count() == 1

        self.pubsub.ack_status = 200
        self.pubsub.expire_leases()
        self.scanner.scan()

        assert IncomingEvent.objects.count() == 1
        assert len(self.pubsub.acked_message_ids) == 1

    def test_a_title_never_reaches_the_text_classifier(self) -> None:
        title = "How do we ship the urgent fix? please review https://gitlab.example.com/g/p/-/merge_requests/9"
        self.pubsub.publish_gitlab(_merge_request(title=title), webhook_id="wh-1")

        self.scanner.scan()

        signals = IncomingEventsScanner().scan()

        assert IncomingEvent.objects.count() == 1
        assert [s.kind for s in signals] == []


class TestStoreOnlyShadow(GitLabEventsTestCase):
    def _drain_asking_an_overlay_that_refuses_a_project_path(self) -> tuple[list[ScanSignal], _MrUrlOnlyReview]:
        review = _MrUrlOnlyReview()
        with patch.object(overlay_loader_mod, "get_overlay", return_value=hooked(SimpleNamespace(), review)):
            return IncomingEventsScanner().scan(), review

    def test_an_event_with_a_handler_is_handled_at_once_with_its_payload_and_not_by_the_overlay_merge_guard(
        self,
    ) -> None:
        loop_row("review")
        preset_admitting("review", admitted=True, also=("inbox",))
        handled: list[tuple[str, str, str, dict[str, Any]]] = []

        def handle(event: IncomingEvent) -> list[ScanSignal]:
            handled.append((event.idempotency_key, event.channel_ref, event.thread_ref, event.payload_json))
            return []

        handler = EventHandler(
            source="gitlab", event_name="merge_request", actions=frozenset({"approved"}), loop="review", handle=handle
        )
        review = _MrUrlOnlyReview()
        overlay = patch.object(overlay_loader_mod, "get_overlay", return_value=hooked(SimpleNamespace(), review))
        with registry_of(handler), overlay:
            self.pubsub.publish_gitlab(_merge_request(action="approved"), webhook_id="wh-1")
            self.scanner.scan()
            IncomingEventsScanner().scan()

        assert handled == [("gitlab:wh-1", "group/project", "7", _merge_request(action="approved"))]
        assert review.calls == []
        (row,) = IncomingEvent.objects.all()
        assert (row.outcome, row.processed_at is not None, row.payload_json) == (
            IncomingEvent.Outcome.HANDLED,
            True,
            {},
        )

    def test_an_event_family_or_action_with_no_handler_leaves_a_settled_identity_row_each(self) -> None:
        handler = EventHandler(
            source="gitlab",
            event_name="merge_request",
            actions=frozenset({"approved"}),
            loop="review",
            handle=lambda _event: [],
        )
        with registry_of(handler), patch.object(event_reactions, "REACTIONS", ()):
            self.pubsub.publish_gitlab(_merge_request(action="open"), webhook_id="wh-open")
            self.pubsub.publish_gitlab({"object_kind": "wiki_page"}, webhook_id="wh-wiki", event="Wiki Page Hook")
            self.scanner.scan()

        rows = IncomingEvent.objects.order_by("idempotency_key")
        assert [(row.idempotency_key, row.outcome, row.processed_at is not None) for row in rows] == [
            ("gitlab:wh-open", IncomingEvent.Outcome.NO_HANDLER, True),
            ("gitlab:wh-wiki", IncomingEvent.Outcome.NO_HANDLER, True),
        ]
        assert len(self.pubsub.acked_message_ids) == 2

    def test_an_approval_no_reaction_settled_is_recorded_and_never_asks_the_overlay_merge_guard(self) -> None:
        IncomingEvent.objects.create(
            source=IncomingEvent.Source.GITLAB,
            channel_ref="group/project",
            thread_ref="7",
            payload_json=_merge_request(action="approved"),
            idempotency_key="gitlab:unsettled",
        )

        signals, review = self._drain_asking_an_overlay_that_refuses_a_project_path()

        assert review.calls == []
        assert [s.kind for s in signals] == ["incoming_event.recorded"]

    def test_a_pipeline_still_running_neither_signals_nor_uses_up_the_drain_budget(self) -> None:
        for number in range(30):
            pipeline = {"object_kind": "pipeline", "object_attributes": {"id": number, "status": "running"}}
            self.pubsub.publish_gitlab(pipeline, webhook_id=f"wh-{number}", event="Pipeline Hook")
        self.scanner.scan()
        waiting = IncomingEvent.objects.create(
            source=IncomingEvent.Source.CI,
            body="pipeline succeeded",
            payload_json={"status": "success"},
            idempotency_key="ci:waiting",
        )

        signals = IncomingEventsScanner(limit=25).scan()

        waiting.refresh_from_db()
        assert waiting.processed_at is not None
        assert [s.kind for s in signals] == ["incoming_event.recorded"]


class TestAcknowledgingOnlyAfterTheStore(GitLabEventsTestCase):
    def test_a_message_whose_store_failed_is_left_unacknowledged_and_the_failure_is_loud(self) -> None:
        self.store_for_the_worker()
        first = self.pubsub.publish_gitlab(_merge_request(iid=1), webhook_id="wh-1")
        second = self.pubsub.publish_gitlab(_merge_request(iid=2), webhook_id="wh-2")
        third = self.pubsub.publish_gitlab(_merge_request(iid=3), webhook_id="wh-3")

        with patch(PERSIST, side_effect=_failing_store_for("gitlab:wh-2")), pytest.raises(ScannerError) as raised:
            self.scanner.scan()

        assert raised.value.detail == "store failed for gitlab:wh-2 (OperationalError), not acknowledged"
        assert self.pubsub.acked_message_ids == [first, third]
        assert [message["messageId"] for message in self.pubsub.leased.values()] == [second]
        assert set(IncomingEvent.objects.values_list("idempotency_key", flat=True)) == {"gitlab:wh-1", "gitlab:wh-3"}

    def test_the_unacknowledged_message_is_stored_once_it_is_redelivered(self) -> None:
        self.store_for_the_worker()
        second = self.pubsub.publish_gitlab(_merge_request(), webhook_id="wh-2")
        with patch(PERSIST, side_effect=_failing_store_for("gitlab:wh-2")), pytest.raises(ScannerError):
            self.scanner.scan()

        self.pubsub.expire_leases()
        self.scanner.scan()

        assert IncomingEvent.objects.filter(idempotency_key="gitlab:wh-2").exists()
        assert self.pubsub.acked_message_ids == [second]


class TestFailingLoudly(GitLabEventsTestCase):
    def test_a_failed_pull_raises_classified_instead_of_reading_as_an_empty_queue(self) -> None:
        expected = {
            503: ScannerErrorClass.UNKNOWN,
            401: ScannerErrorClass.AUTH,
            403: ScannerErrorClass.MISSING_SCOPE,
            429: ScannerErrorClass.RATE_LIMIT,
        }
        for status, error_class in expected.items():
            with self.subTest(status=status):
                self.pubsub.pull_status = status

                with pytest.raises(ScannerError) as raised:
                    self.scanner.scan()

                assert raised.value.error_class is error_class
                assert raised.value.detail == f"pull failed ({status})"

    def test_an_unreachable_pubsub_is_a_network_error(self) -> None:
        self.pubsub.unreachable_hosts.add("pubsub.googleapis.com")

        with pytest.raises(ScannerError) as raised:
            self.scanner.scan()

        assert raised.value.error_class is ScannerErrorClass.NETWORK
        assert raised.value.detail == "pull failed (ConnectError)"

    def test_a_refused_token_raises_and_nothing_is_pulled(self) -> None:
        self.pubsub.token_source.refusal = "the broker is unavailable"

        with pytest.raises(ScannerError) as raised:
            self.scanner.scan()

        assert raised.value.detail == "no access token from the token source (unavailable)"
        assert self.pubsub.pull_bodies == []

    def test_an_overlay_without_a_token_source_fails_loudly_and_calls_nothing(self) -> None:
        self.pubsub.publish_gitlab(_merge_request(), webhook_id="wh-1")

        with pytest.raises(ScannerError) as raised:
            GitLabEventsScanner(subscription=SUBSCRIPTION).scan()

        assert raised.value.error_class is ScannerErrorClass.AUTH
        assert raised.value.detail == "no Pub/Sub token source on this overlay"
        assert self.pubsub.hosts == []

    def test_a_failed_acknowledge_raises_after_the_store(self) -> None:
        self.store_for_the_worker()
        self.pubsub.publish_gitlab(_merge_request(), webhook_id="wh-1")
        self.pubsub.ack_status = 503

        with pytest.raises(ScannerError) as raised:
            self.scanner.scan()

        assert raised.value.detail == "acknowledge failed (503)"
        assert IncomingEvent.objects.filter(idempotency_key="gitlab:wh-1").exists()


class TestPoisonAndOversizeMessages(GitLabEventsTestCase):
    def test_malformed_messages_become_dead_lettered_rows_and_are_acknowledged(self) -> None:
        no_id = self.pubsub.publish(b'{"object_kind": "push"}', {"X-Gitlab-Event": "Push Hook"})
        not_json = self.pubsub.publish(b"<html>gateway error</html>", {"webhook-id": "wh-2"})
        not_an_object = self.pubsub.publish(b"[1, 2]", {"webhook-id": "wh-3"})

        with pytest.raises(ScannerError):
            self.scanner.scan()

        dead = {event.idempotency_key: event for event in IncomingEvent.objects.dead_lettered()}
        assert set(dead) == {f"gitlab:pubsub:{no_id}", f"gitlab:pubsub:{not_json}", f"gitlab:pubsub:{not_an_object}"}
        assert dead[f"gitlab:pubsub:{no_id}"].last_error == "message without webhook-id"
        assert dead[f"gitlab:pubsub:{not_json}"].last_error == "message data is not JSON"
        assert dead[f"gitlab:pubsub:{not_an_object}"].last_error == "message data is not a JSON object"
        assert all(event.processed_at is None for event in dead.values())
        assert not IncomingEvent.objects.unprocessed().exists()
        assert self.pubsub.acked_message_ids == [no_id, not_json, not_an_object]
        assert self.pubsub.queue == []

    def test_a_dead_lettered_row_keeps_the_attributes_and_the_first_2_kb_of_the_data(self) -> None:
        data = b"<html>" + b"x" * 5000
        attributes = {"webhook-id": "wh-9", "X-Gitlab-Event": "Push Hook"}
        message = self.pubsub.publish(data, attributes, publish_time="2026-10-01T10:00:00Z")
        self.pubsub.publish_gitlab(_merge_request(), webhook_id="wh-1")

        self.scanner.scan()

        dead = IncomingEvent.objects.get(idempotency_key=f"gitlab:pubsub:{message}")
        assert dead.payload_json == {
            "attributes": attributes,
            "data": data[:2048].decode(),
            "publish_time": "2026-10-01T10:00:00Z",
        }

    def test_a_pull_where_every_message_is_malformed_raises_once_they_are_stored_and_acknowledged(self) -> None:
        first = self.pubsub.publish(b"nope", {"webhook-id": "wh-1"})
        second = self.pubsub.publish(b"[]", {"webhook-id": "wh-2"})

        with pytest.raises(ScannerError) as raised:
            self.scanner.scan()

        assert raised.value.detail == "all 2 messages of a pull were dead-lettered (relay contract changed?)"
        assert IncomingEvent.objects.dead_lettered().count() == 2
        assert self.pubsub.acked_message_ids == [first, second]

    def test_a_body_omitted_message_has_no_handler_so_it_is_counted_and_acknowledged(self) -> None:
        message = self.pubsub.publish(
            b"",
            {"webhook-id": "wh-big", "X-Gitlab-Event": "Wiki Page Hook", "body-omitted": "true"},
        )

        self.scanner.scan()

        (row,) = IncomingEvent.objects.all()
        assert (row.idempotency_key, row.event_name, row.outcome) == (
            "gitlab:wh-big",
            "wiki_page",
            IncomingEvent.Outcome.NO_HANDLER,
        )
        assert "gitlab:no_handler" in set(ForgeIngestCounter.objects.values_list("kind", flat=True))
        assert self.pubsub.acked_message_ids == [message]
        assert IncomingEventsScanner().scan() == []


class TestBoundedPulls(GitLabEventsTestCase):
    def test_one_tick_handles_at_most_a_fixed_number_of_pulls_and_leaves_the_rest_queued(self) -> None:
        self.store_for_the_worker()
        for number in range(1000):
            self.pubsub.publish_gitlab(_merge_request(iid=number), webhook_id=f"wh-{number}")

        self.scanner.scan()

        assert (PULL_BATCH, MAX_PULLS_PER_TICK) == (50, 5)
        assert IncomingEvent.objects.count() == 250
        assert len(self.pubsub.pull_bodies) == 5
        assert len(self.pubsub.queue) == 750

    def test_an_empty_queue_is_one_pull_and_no_acknowledge(self) -> None:
        self.scanner.scan()

        assert len(self.pubsub.pull_bodies) == 1
        assert self.pubsub.ack_requests == []

    def test_the_tick_ends_on_the_first_empty_pull(self) -> None:
        for number in range(3):
            self.pubsub.publish_gitlab(_merge_request(), webhook_id=f"wh-{number}")

        self.scanner.scan()

        assert len(self.pubsub.pull_bodies) == 2

    def test_a_short_answer_with_backlog_behind_it_is_followed_by_another_pull(self) -> None:
        self.store_for_the_worker()
        self.pubsub.max_per_pull = 2
        for number in range(5):
            self.pubsub.publish_gitlab(_merge_request(), webhook_id=f"wh-{number}")

        self.scanner.scan()

        assert IncomingEvent.objects.count() == 5
        assert len(self.pubsub.pull_bodies) == 4


class TestWhatTheScannerNeverWrites(GitLabEventsTestCase):
    def test_logs_never_carry_message_text_or_the_access_token(self) -> None:
        canary = "CANARY-7f3a"
        self.pubsub.publish_gitlab(_merge_request(title=canary), webhook_id="wh-1")
        self.pubsub.publish(canary.encode(), {"webhook-id": "wh-2"})
        self.pubsub.publish_gitlab(_merge_request(), webhook_id="wh-3")

        store_fails = patch(PERSIST, side_effect=_failing_store_for("gitlab:wh-3"))
        with self.assertLogs(level=logging.DEBUG) as logs, store_fails, pytest.raises(ScannerError):
            self.scanner.scan()

        written = "\n".join(logs.output)
        assert canary not in written
        assert "ya29" not in written


class TestInboxWiring(TestCase):
    def _gitlab_events_jobs(self) -> list[Any]:
        return [job for job in INBOX_LOOP.build_jobs() if job.scanner.name == "gitlab_events"]

    def test_there_is_no_job_while_the_subscription_setting_is_empty(self) -> None:
        assert get_effective_settings().gitlab_events_subscription == ""
        assert self._gitlab_events_jobs() == []

    def test_the_job_is_a_global_one_once_the_setting_names_a_subscription(self) -> None:
        ConfigSetting.objects.set_value("gitlab_events_subscription", SUBSCRIPTION)

        (job,) = self._gitlab_events_jobs()

        assert job.overlay == ""
        assert job.scanner.subscription == SUBSCRIPTION

    def test_the_job_takes_its_token_source_from_the_overlay(self) -> None:
        ConfigSetting.objects.set_value("gitlab_events_subscription", SUBSCRIPTION)
        source = FakeTokenSource()
        overlay = SimpleNamespace(config=SimpleNamespace(get_pubsub_token_source=lambda: source))

        with patch.object(overlay_loader_mod, "get_overlay", return_value=overlay):
            (job,) = self._gitlab_events_jobs()

        assert job.scanner.token_source is source

    def test_clearing_the_setting_turns_the_scanner_off_again(self) -> None:
        ConfigSetting.objects.set_value("gitlab_events_subscription", SUBSCRIPTION)
        ConfigSetting.objects.set_value("gitlab_events_subscription", "")

        assert self._gitlab_events_jobs() == []
