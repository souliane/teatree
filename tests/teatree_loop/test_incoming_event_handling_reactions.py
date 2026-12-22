"""An event runs its ordered reactions, each gated by its own loop's preset, each once when it went through.

The registry, the router, the claim, the preset gate and the table run for real; the reactions are recording stubs.
"""

from collections.abc import Callable
from unittest.mock import patch

from django.test import TestCase, override_settings

from teatree.core.models import IncomingEvent, Mode, ModeOverride
from teatree.core.views._webhook_persistence import IngestionRecord, ingest
from teatree.loop.incoming_event_handling import handle_incoming_event
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.event_handler_types import EventHandler, HandlingOutcome
from teatree.loop.scanners.event_reactions import router as event_reactions
from teatree.loop.scanners.incoming_events import IncomingEventsScanner
from teatree.loops.apps import DeferredIngestDispatch
from tests._incoming_event_handlers import (
    STUB_ACTION,
    STUB_EVENT,
    STUB_SOURCE,
    TASKS_SETTING,
    loop_row,
    pending_review_event,
    registry_of,
    review_handler,
)

FIRST, SECOND = "stub-first-loop", "stub-second-loop"

type Handle = Callable[[IncomingEvent], list[ScanSignal]]


def _admit(**loops: bool) -> None:
    Mode.objects.update_or_create(name="stub-preset", defaults={"entries": loops})
    ModeOverride.objects.set_override("stub-preset", reason="the loops these reactions run under")


def _family_reaction(handle: Handle, loop: str, event_name: str = STUB_EVENT) -> EventHandler:
    return EventHandler(
        source=STUB_SOURCE, event_name=event_name, actions=frozenset({STUB_ACTION}), loop=loop, handle=handle
    )


@override_settings(USE_TZ=True, TASKS=TASKS_SETTING)
class ReactionTestCase(TestCase):
    def setUp(self) -> None:
        loop_row(FIRST)
        loop_row(SECOND)
        _admit(**{FIRST: True, SECOND: True})
        self.seen: list[str] = []
        self.failing: set[str] = set()

        def registered(event: IncomingEvent) -> list[ScanSignal]:
            return self.record("registered")

        def own_mr(event: IncomingEvent) -> list[ScanSignal]:
            return self.record("own_mr")

        def merge(event: IncomingEvent) -> list[ScanSignal]:
            return self.record("merge")

        self.enterContext(registry_of(review_handler(registered, loop=FIRST)))
        family = (_family_reaction(own_mr, FIRST), _family_reaction(merge, SECOND))
        self.enterContext(patch.object(event_reactions, "REACTIONS", family))

    def record(self, name: str) -> list[ScanSignal]:
        self.seen.append(name)
        if name in self.failing:
            msg = f"{name} could not reach its target"
            raise RuntimeError(msg)
        return []

    @staticmethod
    def lease_lapsed(event: IncomingEvent) -> IncomingEvent:
        IncomingEvent.objects.filter(pk=event.pk).update(next_retry_at=None)
        event.refresh_from_db()
        return event


class TestOrderedReactions(ReactionTestCase):
    def test_the_registered_handler_runs_first_then_each_family_in_order(self) -> None:
        event = pending_review_event()

        assert handle_incoming_event(event) is HandlingOutcome.PROCESSED
        assert self.seen == ["registered", "own_mr", "merge"]

    def test_a_reaction_whose_loop_is_held_waits_while_the_others_run_and_then_runs_alone(self) -> None:
        _admit(**{FIRST: True, SECOND: False})
        event = pending_review_event()

        assert handle_incoming_event(event) is HandlingOutcome.DEFERRED
        assert self.seen == ["registered", "own_mr"]

        _admit(**{FIRST: True, SECOND: True})
        assert handle_incoming_event(self.lease_lapsed(event)) is HandlingOutcome.PROCESSED
        assert self.seen == ["registered", "own_mr", "merge"]

    def test_every_loop_held_defers_the_event_untouched(self) -> None:
        _admit(**{FIRST: False, SECOND: False})
        event = pending_review_event()

        assert handle_incoming_event(event) is HandlingOutcome.DEFERRED
        assert self.seen == []
        event.refresh_from_db()
        assert event.next_retry_at is None

    def test_a_failing_reaction_stops_the_ones_after_it_and_the_retry_resumes_at_it(self) -> None:
        self.failing = {"own_mr"}
        event = pending_review_event()
        waiting_runner = IncomingEvent.objects.get(pk=event.pk)

        assert handle_incoming_event(event) is HandlingOutcome.RETRY
        assert self.seen == ["registered", "own_mr"]

        self.failing = set()
        self.lease_lapsed(event)
        assert handle_incoming_event(waiting_runner) is HandlingOutcome.PROCESSED
        assert self.seen == ["registered", "own_mr", "own_mr", "merge"]


class TestReactionsHandledAtOnce(ReactionTestCase):
    @staticmethod
    def delivery() -> IngestionRecord:
        return IngestionRecord(
            source="gitlab",
            idempotency_key="gitlab:d-1",
            event_name="note",
            action="create",
            channel_ref="team/project",
            thread_ref="7",
        )

    def setUp(self) -> None:
        super().setUp()

        def note_reaction(event: IncomingEvent) -> list[ScanSignal]:
            return self.record("note_reaction")

        self.enterContext(registry_of())
        self.enterContext(patch.object(event_reactions, "REACTIONS", (_note(note_reaction, FIRST),)))

    def test_an_event_only_a_family_reads_is_handled_at_once(self) -> None:
        ingest(self.delivery())

        assert self.seen == ["note_reaction"]
        (row,) = IncomingEvent.objects.all()
        assert (row.processed_at is not None, row.outcome) == (True, IncomingEvent.Outcome.HANDLED)

    def test_an_event_a_held_reaction_reads_is_kept_unsettled_and_nothing_runs(self) -> None:
        _admit(**{FIRST: False})

        ingest(self.delivery())

        assert self.seen == []
        assert IncomingEvent.objects.filter(processed_at__isnull=True).count() == 1


def _note(handle: Handle, loop: str) -> EventHandler:
    return EventHandler(source="gitlab", event_name="note", loop=loop, handle=handle)


class TestAFamilyOnlyEventIsRouted(TestCase):
    def test_the_ingest_seam_and_the_drain_budget_see_an_event_only_a_family_reads(self) -> None:
        def note_reaction(event: IncomingEvent) -> list[ScanSignal]:
            return []

        record = IngestionRecord(source="gitlab", idempotency_key="gitlab:d-2", event_name="note", action="create")
        with registry_of(), patch.object(event_reactions, "REACTIONS", (_note(note_reaction, FIRST),)):
            assert DeferredIngestDispatch().handles(record) is True
            assert ("gitlab", "note") in event_reactions.routed_keys()

        with registry_of():
            assert DeferredIngestDispatch().handles(record) is False

    def test_the_drain_hands_an_event_only_a_family_reads_to_its_runner(self) -> None:
        def note_reaction(event: IncomingEvent) -> list[ScanSignal]:
            return []

        ran: list[int] = []
        IncomingEvent.objects.create(
            source="gitlab", event_name="note", action="create", idempotency_key="gitlab:d-3", payload_json={"x": 1}
        )

        def runner(event: IncomingEvent) -> HandlingOutcome:
            ran.append(event.pk)
            return HandlingOutcome.PROCESSED

        with registry_of(), patch.object(event_reactions, "REACTIONS", (_note(note_reaction, FIRST),)):
            IncomingEventsScanner(runner=runner).scan()

        assert len(ran) == 1
