"""Every path that creates a coordinating task records who asks; a task without that record gets a read-only run."""

from io import StringIO

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.agents.coordinator_capabilities import COLLEAGUE_RUN, capabilities_for
from teatree.core.models import Session, Task, Ticket
from teatree.core.models.asker import asker_is_admin
from teatree.core.models.task_handoff import schedule_card_discussion
from teatree.loop.slack_answer.coordinator_route import start_coordinator_task
from teatree.loop.slack_answer.orchestration import WorkOrigin
from teatree.types import AskerLevel


def _coordinating(level: str | None) -> Task:
    ticket = Ticket.objects.create(overlay="t3-teatree")
    return Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket, overlay="t3-teatree"),
        phase="coordinating",
        status=Task.Status.COMPLETED,
        slack_origin={} if level is None else {"asker_level": level},
    )


def _level(task: Task) -> str | None:
    return task.slack_answer_context().get("asker_level")


class TestEachCreationPathStampsTheAsker(TestCase):
    def test_a_slack_message_stamps_the_level_it_was_read_with(self) -> None:
        for level in (AskerLevel.ADMIN, AskerLevel.COLLEAGUE):
            with self.subTest(level=level):
                ts = f"{len(level)}.1"
                origin = WorkOrigin(
                    overlay="t3-teatree", channel="C1", slack_ts=ts, coalesced_ts=(ts,), text="hi", level=level
                )

                assert _level(start_coordinator_task(origin, said=f"hi {level}")) == level

    def test_a_slack_message_with_no_level_starts_a_run_that_is_not_an_admins(self) -> None:
        origin = WorkOrigin(overlay="t3-teatree", channel="C1", slack_ts="9.1", coalesced_ts=("9.1",), text="hi")

        task = start_coordinator_task(origin, said="hi unlabelled")

        assert capabilities_for(task.slack_answer_context()) is COLLEAGUE_RUN

    def test_a_mailbox_continuation_carries_its_parents_whole_origin(self) -> None:
        parent = _coordinating(AskerLevel.COLLEAGUE)
        parent.merge_slack_origin(channel="C1", slack_ts="1.1")

        continuation = schedule_card_discussion(parent, event_id="e1", message="news")

        assert continuation.slack_answer_context() == {"asker_level": "colleague", "channel": "C1", "slack_ts": "1.1"}

    def test_a_continuation_of_an_unstamped_run_stays_unstamped(self) -> None:
        continuation = schedule_card_discussion(_coordinating(None), event_id="e2", message="news")

        assert _level(continuation) is None

    def test_no_command_creates_a_coordinating_task(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree")

        with pytest.raises(SystemExit):
            call_command(
                "tasks", "create", str(ticket.pk), "--phase", "coordinating", "--reason", "x", stderr=StringIO()
            )

        assert not Task.objects.filter(ticket=ticket).exists()


class TestAnUnstampedRunIsReadOnly(TestCase):
    def test_no_level_is_not_an_admin_and_gets_the_read_only_run(self) -> None:
        assert not asker_is_admin({})
        assert capabilities_for({}) is COLLEAGUE_RUN
