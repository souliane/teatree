from datetime import timedelta
from typing import TYPE_CHECKING
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

from django.test import TestCase, override_settings
from django.utils import timezone

from teatree.backends.gitlab.http_client import ProjectInfo
from teatree.core.models import IncomingEvent, PullRequest, ReplayCursor, Ticket
from teatree.core.reply_transport import NoopReplier
from teatree.core.views._webhook_persistence import reset_wake_floor
from teatree.loop.incoming_event_handling import SHIP_LOOP, handle_incoming_event
from teatree.loop.scanners.event_handler_types import HandlingOutcome
from teatree.loop.scanners.gitlab_replay import GitLabReplayScanner, ReplayApi
from teatree.loop.scanners.incoming_events import IncomingEventsScanner
from teatree.loops.timer_chains import enqueue_loop_timer, pending_loop_timers
from tests._incoming_event_handlers import TASKS_SETTING, loop_row, preset_admitting
from tests._source_activity_kit import declare_factory_logins

if TYPE_CHECKING:
    from teatree.core.models import ReplyDispatch
    from teatree.loop.scanners.base import ScanSignal

PROJECT = "https://gitlab.com/example-group/tooling/billingapi"
REPLAY_SLUG = "example-team/example-project"
REPLAY_MR = f"https://gitlab.com/{REPLAY_SLUG}/-/merge_requests/7"


class _Replier(NoopReplier):
    def __init__(self) -> None:
        super().__init__()
        self.dms: list[str] = []

    def post_dm(self, *, event: IncomingEvent, actor: str, body: str, idempotency_key: str) -> "ReplyDispatch":
        self.dms.append(body)
        return super().post_dm(event=event, actor=actor, body=body, idempotency_key=idempotency_key)


def _gitlab_event(key: str, *, actor: str, kind: str, body: str = "urgent: the pipeline is broken") -> IncomingEvent:
    return IncomingEvent.objects.create(
        source=IncomingEvent.Source.GITLAB,
        idempotency_key=f"gitlab:{key}",
        actor=actor,
        channel_ref="example-group/tooling/billingapi",
        body=body,
        payload_json={"object_kind": kind, "project": {"web_url": PROJECT}},
    )


class TestAGitLabNoteRoutesOnlyWhenAPersonWroteIt(TestCase):
    def setUp(self) -> None:
        declare_factory_logins(self, {"gitlab.com": ["Factory-Agent"]})
        self.replier = _Replier()

    def scan(self) -> list["ScanSignal"]:
        return IncomingEventsScanner(replier=self.replier, runner=handle_incoming_event).scan()

    def test_a_note_from_a_person_is_routed_and_the_owner_is_told(self) -> None:
        event = _gitlab_event("human", actor="a-colleague", kind="note")

        assert [signal.kind for signal in self.scan()] == ["incoming_event.alert"]
        assert len(self.replier.dms) == 1
        event.refresh_from_db()
        assert event.processed_at is not None

    def test_a_note_from_automation_or_nobody_is_marked_processed_with_no_signal_and_no_message(self) -> None:
        events = [
            _gitlab_event(actor, actor=actor, kind="note")
            for actor in ("factory-bot", "FACTORY-AGENT", "project_9_bot_ab12", "ExampleCodeReviewBot", "")
        ]

        assert self.scan() == []
        assert self.replier.dms == []
        for event in events:
            event.refresh_from_db()
            assert event.processed_at is not None, event.actor

    def test_a_relay_row_names_its_kind_in_event_name_and_is_judged_the_same_way(self) -> None:
        IncomingEvent.objects.create(
            source=IncomingEvent.Source.GITLAB,
            idempotency_key="gitlab:by-name",
            event_name="note",
            actor="factory-bot",
            body="urgent: the pipeline is broken",
        )

        assert self.scan() == []
        assert self.replier.dms == []

    def test_a_bot_pipeline_or_push_event_routes_as_before(self) -> None:
        _gitlab_event("pipeline", actor="factory-bot", kind="pipeline")
        _gitlab_event("push", actor="factory-bot", kind="push")

        assert sorted(signal.kind for signal in self.scan()) == ["incoming_event.alert", "incoming_event.recorded"]

    def test_a_slack_message_with_no_actor_routes_as_before(self) -> None:
        IncomingEvent.objects.create(
            source=IncomingEvent.Source.SLACK,
            idempotency_key="slack:no-actor",
            body="urgent: the pipeline is broken",
            payload_json={"event": {"type": "message"}},
        )

        assert [signal.kind for signal in self.scan()] == ["incoming_event.alert"]


@override_settings(TASKS=TASKS_SETTING)
class TestTheOverlayReplayUsesTheSameMergeRequestOwnershipAsADelivery(TestCase):
    def setUp(self) -> None:
        reset_wake_floor()
        declare_factory_logins(self, {"gitlab.com": ["Factory-Agent"]})
        loop_row(SHIP_LOOP)
        preset_admitting(SHIP_LOOP, admitted=True)
        self.far = timezone.now() + timedelta(hours=1)
        enqueue_loop_timer(SHIP_LOOP, run_after=self.far)
        ticket = Ticket.objects.create(
            issue_url=f"https://gitlab.com/{REPLAY_SLUG}/-/issues/1", role=Ticket.Role.AUTHOR
        )
        PullRequest.objects.create(
            ticket=ticket,
            url=REPLAY_MR,
            repo=REPLAY_SLUG,
            iid="7",
            state=PullRequest.State.OPEN,
        )

    @staticmethod
    def replay(*, actor: str = "colleague", labels: list[str] | None = None, pipeline_only: bool = False) -> None:
        now = timezone.now()
        mr_updated_at = (now - timedelta(hours=2) if pipeline_only else now).isoformat()
        mr: dict[str, object] = {
            "iid": 7,
            "state": "opened",
            "created_at": mr_updated_at,
            "updated_at": mr_updated_at,
            "web_url": REPLAY_MR,
        }
        if labels is not None:
            mr["labels"] = labels
        note = {"id": 14, "author": {"username": actor}, "created_at": now.isoformat(), "updated_at": now.isoformat()}
        pipeline = {
            "id": 12,
            "sha": "a" * 40,
            "status": "running",
            "ref": "refs/merge-requests/7/head",
            "updated_at": now.isoformat(),
        }

        def list_changes(endpoint: str, *, require_list: bool = False) -> list[dict[str, object]]:
            params = parse_qs(urlsplit(endpoint).query)
            if "/repository/commits?" in endpoint:
                return []
            if "/notes?" in endpoint:
                return [note]
            if "/pipelines?" in endpoint:
                return [pipeline] if pipeline_only else []
            if "iids[]" in params:
                return [mr]
            return [] if pipeline_only else [mr]

        api = Mock(spec=ReplayApi)
        api.resolve_project.return_value = ProjectInfo(101, REPLAY_SLUG, "example-project")
        api.get_json_paginated.side_effect = list_changes
        if pipeline_only:
            ReplayCursor.objects.advance(
                project=REPLAY_SLUG, family=ReplayCursor.MERGE_REQUESTS, to=now - timedelta(minutes=30)
            )
        GitLabReplayScanner(projects=dict, api=api).replay_project(REPLAY_SLUG)

    def test_a_replayed_note_of_a_tracked_merge_request_is_admitted(self) -> None:
        self.replay()

        assert handle_incoming_event(IncomingEvent.objects.get(event_name="note")) is HandlingOutcome.PROCESSED
        assert pending_loop_timers(SHIP_LOOP)[0].run_after <= timezone.now()

    def test_a_running_pipeline_of_an_unchanged_tracked_merge_request_leaves_no_row_and_wakes_nothing(self) -> None:
        self.replay(pipeline_only=True)

        assert not IncomingEvent.objects.filter(event_name="pipeline").exists()
        assert pending_loop_timers(SHIP_LOOP)[0].run_after == self.far
        assert not PullRequest.objects.pipeline_poll_stands_down(slug=REPLAY_SLUG, pr_id=7, last_read=timezone.now())

    def test_a_replayed_note_without_a_local_row_uses_the_forge_labels(self) -> None:
        PullRequest.objects.all().delete()
        self.replay(labels=["factory::vm-box"])

        assert handle_incoming_event(IncomingEvent.objects.get(event_name="note")) is HandlingOutcome.PROCESSED

    def test_a_replayed_note_marked_for_another_box_is_refused_even_when_tracked_locally(self) -> None:
        self.replay(labels=["factory::kube-box"])

        event = IncomingEvent.objects.get(event_name="note")
        assert handle_incoming_event(event) is HandlingOutcome.SKIPPED
        event.refresh_from_db()
        assert event.outcome == IncomingEvent.Outcome.NOT_ADMITTED
        assert pending_loop_timers(SHIP_LOOP)[0].run_after == self.far

    def test_a_replayed_note_by_the_declared_factory_login_does_not_wake_the_ship_loop(self) -> None:
        self.replay(actor="Factory-Agent")

        event = IncomingEvent.objects.get(event_name="note")
        assert handle_incoming_event(event) is HandlingOutcome.SKIPPED
        event.refresh_from_db()
        assert event.outcome == IncomingEvent.Outcome.NOT_ADMITTED
        assert pending_loop_timers(SHIP_LOOP)[0].run_after == self.far
