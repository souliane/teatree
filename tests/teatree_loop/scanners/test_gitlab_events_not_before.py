"""The pull consumer starts listening from the moment a subscription is first pulled: older messages are dropped.

Only HTTP is faked; the watermark file, the scanner, the ingest entry point and the handler registry run for real.
"""

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.models import ConfigSetting, ConfigSettingChange, IncomingEvent
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.event_handler_types import EventHandler
from teatree.loop.scanners.gitlab_events import (
    MAX_BACKLOG_PULLS_PER_TICK,
    PULL_BATCH,
    TICK_BUDGET_SECONDS,
    GitLabEventsScanner,
    events_not_before,
    record_events_not_before,
)
from tests._incoming_event_handlers import loop_row, preset_admitting, registry_of
from tests.teatree_backends._fake_pubsub import SUBSCRIPTION, FakePubsub

LONG_AGO = "2026-11-10T08:00:00Z"
EARLIER_ATTEMPT = datetime(2026, 11, 18, 11, 50, 21, tzinfo=UTC)


def _merge_request(iid: int) -> dict[str, Any]:
    return {
        "object_kind": "merge_request",
        "user": {"username": "alice"},
        "project": {"id": 101, "path_with_namespace": "group/project"},
        "object_attributes": {"iid": iid, "action": "approved"},
    }


@dataclass
class RecordingHandler:
    seen: list[str] = field(default_factory=list)

    def __call__(self, event: IncomingEvent) -> list[ScanSignal]:
        self.seen.append(event.thread_ref)
        return []


class NotBeforeTestCase(TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(TemporaryDirectory(prefix="t3-not-before-")))
        self.enterContext(self.settings(GITLAB_EVENTS_WATERMARK_DIR=str(self.directory)))
        self.pubsub = FakePubsub()
        self.enterContext(self.pubsub.installed())
        loop_row("review")
        preset_admitting("review", admitted=True, also=("inbox",))
        self.handler = RecordingHandler()
        handler = EventHandler(source="gitlab", event_name="merge_request", loop="review", handle=self.handler)
        self.enterContext(registry_of(handler))
        self.scanner = GitLabEventsScanner(subscription=SUBSCRIPTION, token_source=self.pubsub.token_source)

    def publish(self, iid: int, *, at: str) -> str:
        attributes = {"webhook-id": f"wh-{iid}", "X-Gitlab-Event": "Merge Request Hook"}
        return self.pubsub.publish(json.dumps(_merge_request(iid)).encode(), attributes, publish_time=at)

    @staticmethod
    def later() -> str:
        return (datetime.now(UTC) + timedelta(minutes=1)).strftime("%Y-%m-%dT%H:%M:%SZ")


class TestListeningFromNow(NotBeforeTestCase):
    def test_a_backlog_older_than_the_first_pull_is_acknowledged_and_dropped(self) -> None:
        old = [self.publish(iid, at=LONG_AGO) for iid in (1, 2, 3)]

        self.scanner.scan()

        assert self.pubsub.acked_message_ids == old
        assert self.pubsub.queue == []
        assert self.handler.seen == []
        assert IncomingEvent.objects.count() == 0

    def test_a_message_published_after_the_first_pull_is_handled(self) -> None:
        self.scanner.scan()
        new = self.publish(7, at=self.later())

        self.scanner.scan()

        assert self.handler.seen == ["7"]
        assert self.pubsub.acked_message_ids == [new]

    def test_the_watermark_is_recorded_once_and_never_moves(self) -> None:
        self.scanner.scan()
        recorded = events_not_before(SUBSCRIPTION)

        self.scanner.scan()

        assert recorded is not None
        assert events_not_before(SUBSCRIPTION) == recorded
        assert len(list(self.directory.glob("*.json"))) == 1

    def test_each_subscription_has_its_own_watermark(self) -> None:
        first = events_not_before(SUBSCRIPTION)
        second = events_not_before("projects/other/subscriptions/gitlab-events-other")

        assert first is not None
        assert second is not None
        assert len(list(self.directory.glob("*.json"))) == 2

    def test_a_message_with_no_readable_publish_time_is_handled_not_dropped(self) -> None:
        self.scanner.scan()
        self.publish(8, at="not-a-time")

        self.scanner.scan()

        assert self.handler.seen == ["8"]

    def test_an_unreadable_watermark_drops_nothing(self) -> None:
        self.scanner.scan()
        (watermark,) = self.directory.glob("*.json")
        watermark.write_text("not json", encoding="utf-8")
        self.publish(9, at=LONG_AGO)

        with self.assertLogs("teatree.loop.scanners.gitlab_events", level="WARNING"):
            self.scanner.scan()

        assert self.handler.seen == ["9"]


class TestSwitchingThePullOnListensFromThen(NotBeforeTestCase):
    def setUp(self) -> None:
        super().setUp()
        record_events_not_before(SUBSCRIPTION, EARLIER_ATTEMPT)

    def test_switching_on_moves_a_mark_left_by_an_earlier_attempt_to_the_switch(self) -> None:
        between = self.publish(1, at="2026-11-19T09:00:00Z")
        ConfigSetting.objects.set_value("gitlab_events_subscription", SUBSCRIPTION)
        after = self.publish(2, at=self.later())

        self.scanner.scan()

        assert self.pubsub.acked_message_ids == [between, after]
        assert self.handler.seen == ["2"]
        moved = events_not_before(SUBSCRIPTION)
        assert moved is not None
        assert moved > datetime.now(UTC) - timedelta(minutes=1)

    def test_switching_off_and_on_again_moves_the_mark_again(self) -> None:
        first_switch = EARLIER_ATTEMPT + timedelta(days=1)
        ConfigSetting.objects.set_value("gitlab_events_subscription", SUBSCRIPTION)
        ConfigSetting.objects.set_value("gitlab_events_subscription", "")
        ConfigSettingChange.objects.update(changed_at=first_switch)
        assert events_not_before(SUBSCRIPTION) == first_switch

        ConfigSetting.objects.set_value("gitlab_events_subscription", SUBSCRIPTION)

        again = events_not_before(SUBSCRIPTION)
        assert again is not None
        assert again > first_switch

    def test_a_mark_newer_than_the_switch_is_kept(self) -> None:
        ConfigSetting.objects.set_value("gitlab_events_subscription", SUBSCRIPTION)
        ConfigSettingChange.objects.update(changed_at=EARLIER_ATTEMPT - timedelta(days=1))

        assert events_not_before(SUBSCRIPTION) == EARLIER_ATTEMPT

    def test_rewriting_the_same_subscription_is_not_a_switch(self) -> None:
        ConfigSetting.objects.set_value("gitlab_events_subscription", SUBSCRIPTION)
        ConfigSettingChange.objects.update(changed_at=EARLIER_ATTEMPT - timedelta(days=1))
        ConfigSetting.objects.set_value("gitlab_events_subscription", SUBSCRIPTION, authorized_by="another writer")

        assert events_not_before(SUBSCRIPTION) == EARLIER_ATTEMPT

    def test_switching_another_subscription_on_leaves_this_mark(self) -> None:
        ConfigSetting.objects.set_value("gitlab_events_subscription", "projects/other/subscriptions/other")

        assert events_not_before(SUBSCRIPTION) == EARLIER_ATTEMPT

    def test_a_recorded_switch_writes_the_mark_once(self) -> None:
        ConfigSetting.objects.set_value("gitlab_events_subscription", SUBSCRIPTION)
        moved = events_not_before(SUBSCRIPTION)
        self.directory.chmod(0o500)
        self.addCleanup(self.directory.chmod, 0o700)

        assert moved != EARLIER_ATTEMPT
        assert [events_not_before(SUBSCRIPTION) for _ in range(3)] == [moved] * 3

    def test_a_ledger_row_that_is_not_a_global_switch_leaves_the_mark(self) -> None:
        for scope, action in (("", "legacy"), ("", "attest"), ("some-overlay", "set")):
            ConfigSettingChange.record(
                key="gitlab_events_subscription",
                scope=scope,
                action=action,
                values=(None, SUBSCRIPTION),
                written_by="someone",
            )

        assert events_not_before(SUBSCRIPTION) == EARLIER_ATTEMPT


class TestTheBacklogDrainIsBounded(NotBeforeTestCase):
    def test_one_tick_drops_at_most_a_fixed_number_of_pulls_and_leaves_the_rest_queued(self) -> None:
        backlog = MAX_BACKLOG_PULLS_PER_TICK * PULL_BATCH
        for iid in range(backlog + 500):
            self.publish(iid, at=LONG_AGO)

        self.scanner.scan()

        assert (MAX_BACKLOG_PULLS_PER_TICK, PULL_BATCH) == (40, 50)
        assert len(self.pubsub.acked_message_ids) == backlog
        assert len(self.pubsub.queue) == 500
        assert IncomingEvent.objects.count() == 0

    def test_the_tick_stops_when_its_time_budget_is_spent(self) -> None:
        for iid in range(1000):
            self.publish(iid, at=LONG_AGO)
        seconds = iter(range(0, 10_000, 8))
        scanner = GitLabEventsScanner(
            subscription=SUBSCRIPTION, token_source=self.pubsub.token_source, clock=lambda: float(next(seconds))
        )

        scanner.scan()

        assert TICK_BUDGET_SECONDS == 20
        assert len(self.pubsub.pull_bodies) == 2
        assert len(self.pubsub.queue) == 900


class TestTheMarkIsWrittenSafely(NotBeforeTestCase):
    def test_two_writers_racing_on_the_first_pull_both_finish_and_leave_one_readable_mark(self) -> None:
        first, second = datetime(2026, 11, 17, 8, tzinfo=UTC), datetime(2026, 11, 17, 9, tzinfo=UTC)
        real_replace = Path.replace
        interleaved: list[Path] = []

        def replace_after_the_other_writer(source: Path, target: Path) -> Path:
            if not interleaved:
                interleaved.append(source)
                record_events_not_before(SUBSCRIPTION, second)
            return real_replace(source, target)

        with patch.object(Path, "replace", replace_after_the_other_writer):
            record_events_not_before(SUBSCRIPTION, first)

        assert interleaved
        assert events_not_before(SUBSCRIPTION) in {first, second}
        assert [path.suffix for path in self.directory.iterdir()] == [".json"]

    def test_an_unwritable_mark_fails_the_scan_with_its_own_error(self) -> None:
        self.directory.chmod(0o500)
        self.addCleanup(self.directory.chmod, 0o700)
        self.publish(10, at=LONG_AGO)

        with pytest.raises(PermissionError) as raised:
            self.scanner.scan()

        assert raised.value.__context__ is None
        assert self.pubsub.acked_message_ids == []
