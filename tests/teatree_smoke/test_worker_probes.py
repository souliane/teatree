"""The event checks prove the effect of an event (a counted wake, nothing left waiting), never a stored row."""

import ast
import datetime as dt
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from teatree.core.intake.forge_ingest_counting import INGEST_COUNTERS
from teatree.core.models import ForgeIngestCounter, PendingChatInjection, PullRequest, Ticket
from teatree.core.models.incoming_event import IncomingEvent
from teatree.core.models.loop import Loop
from teatree.core.models.transition import TicketTransition
from teatree.core.views import _webhook_persistence
from teatree.core.views._webhook_persistence import set_loop_waker
from teatree.loop.incoming_event_handling import MERGE_REQUEST_CHANGED, NOTE_ADDED, PIPELINE_FINISHED
from teatree.loop.scanners.event_reactions.loops import wake_kind
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.smoke.connector_probes import WORKER_CHECKS
from teatree.smoke.smoke_blockers import match
from teatree.smoke.smoke_rubric import BLOCKED, FAILED, NOT_TESTABLE, WORKED
from teatree.smoke.worker_probes import RunContext, event_effect, ship_ran_after_the_last_wake
from tests._factory_owned import instance_sources

_SLUG = "example-group/tooling/example-factory"


def _minutes_ago(minutes: float) -> dt.datetime:
    """Against the clock the probe reads, so a test run long after import still sees a fresh event as fresh."""
    return timezone.now() - dt.timedelta(minutes=minutes)


class EventProbeCase(TestCase):
    def setUp(self) -> None:
        self.woken: list[str] = []
        self.addCleanup(set_loop_waker, _webhook_persistence._WAKE.waker)
        set_loop_waker(self.woken.append)
        INGEST_COUNTERS.reset()
        self.addCleanup(INGEST_COUNTERS.reset)
        self.ticket = Ticket.objects.create(
            overlay=FACTORY_OVERLAY, role=Ticket.Role.AUTHOR, issue_url=f"https://gitlab.com/{_SLUG}/-/work_items/901"
        )
        self.merge_request = PullRequest.objects.create(
            ticket=self.ticket,
            overlay=FACTORY_OVERLAY,
            url=f"https://gitlab.com/{_SLUG}/-/merge_requests/77",
            repo=_SLUG,
            iid="77",
            state=PullRequest.State.OPEN,
        )
        opened = TicketTransition.objects.create(ticket=self.ticket, from_state="x", to_state=Ticket.State.PR_OPENED)
        TicketTransition.objects.filter(pk=opened.pk).update(created_at=_minutes_ago(30))
        self.context = RunContext(self.ticket, {"slack_user_read_message": ""})

    def _event(self, name: str, *, iid: str = "77", handled: bool = True, minutes_ago: float = 10) -> IncomingEvent:
        return IncomingEvent.objects.create(
            source="gitlab",
            event_name=name,
            channel_ref=_SLUG,
            thread_ref=iid,
            received_at=_minutes_ago(minutes_ago),
            processed_at=_minutes_ago(minutes_ago) if handled else None,
            idempotency_key=f"{name}-{iid}-{minutes_ago}-{handled}",
        )

    def _count(self, name: str, *, minutes_ago: float = 10) -> None:
        ForgeIngestCounter.objects.add(
            window_start=_minutes_ago(minutes_ago), kind=wake_kind("gitlab", "ship", name), count=1
        )


class TestAnEventThatWasActedOn(EventProbeCase):
    def test_a_note_on_the_runs_merge_request_wakes_the_ship_loop_and_the_check_reads_that_wake(self) -> None:
        NOTE_ADDED.handle(self._event("note", minutes_ago=0))

        answer = WORKER_CHECKS["event-note"](self.context)

        assert self.woken == ["ship"]
        assert (answer.result, answer.evidence) == (WORKED, "1 wakes counted, 1 events stored, 0 waiting")

    def test_an_event_handled_at_once_and_never_stored_still_works(self) -> None:
        self._count("pipeline")

        answer = event_effect(PIPELINE_FINISHED)(self.context)

        assert (answer.result, answer.evidence) == (WORKED, "1 wakes counted, 0 events stored, 0 waiting")

    def test_a_note_on_a_merge_request_the_factory_does_not_follow_counts_no_wake(self) -> None:
        NOTE_ADDED.handle(self._event("note", iid="78", minutes_ago=0))

        assert self.woken == []
        assert not ForgeIngestCounter.objects.exists()


class TestAnEventThatWasNotActedOn(EventProbeCase):
    def test_a_stored_row_alone_is_no_proof_the_event_was_acted_on(self) -> None:
        self._event("merge_request")

        answer = event_effect(MERGE_REQUEST_CHANGED)(self.context)

        assert answer.result == FAILED
        assert answer.evidence == "event did not wake the ship loop: 0 wakes counted, 1 events stored, 0 waiting"
        assert match(answer.evidence).key == "event-no-wake"

    def test_an_event_kept_and_still_waiting_after_the_grace_fails_even_when_another_one_woke_the_loop(self) -> None:
        self._count("note")
        self._event("note", handled=False, minutes_ago=5)

        answer = event_effect(NOTE_ADDED)(self.context)

        assert answer.result == FAILED
        assert answer.evidence == "event not handled: 1 wakes counted, 1 events stored, 1 waiting"
        assert match(answer.evidence).key == "event-not-handled"

    def test_an_event_kept_a_moment_ago_is_not_yet_waiting(self) -> None:
        self._count("note")
        self._event("note", handled=False, minutes_ago=1)

        assert event_effect(NOTE_ADDED)(self.context).result == WORKED

    def test_no_event_at_all_is_blocked_on_the_event_route(self) -> None:
        answer = event_effect(NOTE_ADDED)(self.context)

        assert answer.result == BLOCKED
        assert answer.evidence.startswith("no note event reached the factory")
        assert "event route" in answer.fix

    def test_a_wake_counted_outside_the_life_of_the_merge_request_is_not_this_runs(self) -> None:
        self._count("note", minutes_ago=90)

        assert event_effect(NOTE_ADDED)(self.context).result == BLOCKED

    def test_a_run_with_no_merge_request_is_blocked(self) -> None:
        self.merge_request.delete()

        assert event_effect(NOTE_ADDED)(self.context).result == BLOCKED


class TestTheShipLoopRanAfterTheWake(EventProbeCase):
    def _ship_ran(self, minutes_ago: float | None) -> None:
        Loop.objects.update_or_create(
            name="ship",
            defaults={
                "last_run_at": None if minutes_ago is None else _minutes_ago(minutes_ago),
                "script": "src/teatree/loops/ship/loop.py",
                "delay_seconds": 60,
            },
        )

    def test_a_run_of_the_loop_after_the_last_counted_wake_works(self) -> None:
        self._count("note", minutes_ago=10)
        self._ship_ran(9)

        answer = ship_ran_after_the_last_wake(self.context)

        assert answer.result == WORKED
        assert "the ship loop ran after it" in answer.evidence

    def test_a_loop_that_has_not_run_since_the_wake_fails(self) -> None:
        self._count("pipeline", minutes_ago=10)
        self._ship_ran(20)

        answer = ship_ran_after_the_last_wake(self.context)

        assert answer.result == FAILED
        assert match(answer.evidence).key == "event-no-wake"

    def test_no_counted_wake_is_not_testable_yet(self) -> None:
        self._ship_ran(1)

        assert ship_ran_after_the_last_wake(self.context).result == NOT_TESTABLE


class TestAnAdminMentionOfTheBot(EventProbeCase):
    _ADMIN = "U0ADMIN"

    def setUp(self) -> None:
        super().setUp()
        admins = patch(
            "teatree.smoke.worker_probes.configured_slack_owner_ids", return_value={FACTORY_OVERLAY: self._ADMIN}
        )
        admins.start()
        self.addCleanup(admins.stop)

    def _mention(self, *, user: str = _ADMIN, minutes_ago: float = 10, answered_after: float | None = 0.5) -> None:
        PendingChatInjection.objects.create(
            overlay=FACTORY_OVERLAY,
            channel="C0ADMIN",
            slack_ts=f"{user}-{minutes_ago}",
            user_id=user,
            text="invented mention text",
            bot_mention=True,
            received_at=_minutes_ago(minutes_ago),
            loop_replied_at=None if answered_after is None else _minutes_ago(minutes_ago - answered_after),
        )

    def test_an_answered_admin_mention_while_the_run_was_open_works_with_the_seconds_and_no_text(self) -> None:
        self._mention()

        answer = WORKER_CHECKS["slack-mention"](self.context)

        assert (answer.result, answer.evidence) == (WORKED, "1 admin mentions read, the latest answered in 30 seconds")

    def test_an_unanswered_admin_mention_fails(self) -> None:
        self._mention(answered_after=None)

        answer = WORKER_CHECKS["slack-mention"](self.context)

        assert (answer.result, answer.evidence) == (FAILED, "1 admin mentions read, the latest has no answer")
        assert answer.fix

    def test_a_mention_from_anyone_else_is_not_read_and_no_mention_is_not_testable_yet(self) -> None:
        self._mention(user="U0BOT")

        answer = WORKER_CHECKS["slack-mention"](self.context)

        assert (answer.result, answer.evidence) == (NOT_TESTABLE, "0 admin mentions read while the run was open")
        assert "mention the factory bot" in answer.fix


def _spelled_state_sets(source: str) -> list[int]:
    landed = {"MERGED", "RETRO_RECORDED", "DELIVERED"}
    return [
        node.lineno
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Tuple | ast.Set | ast.List)
        and {element.attr for element in node.elts if isinstance(element, ast.Attribute)} == landed
        and len(node.elts) == len(landed)
    ]


def test_the_overlay_reads_landed_states_from_the_ticket_model() -> None:
    copies = {str(path): lines for path in instance_sources() if (lines := _spelled_state_sets(path.read_text()))}

    assert copies == {}


def test_a_hand_spelled_set_of_landed_states_is_seen() -> None:
    assert _spelled_state_sets("S = (Ticket.State.MERGED, Ticket.State.RETRO_RECORDED, Ticket.State.DELIVERED)\n") == [
        1
    ]
