# test-path: cross-cutting — a delivery through ingest, the reaction, the shared steer route and the brief.
"""A description edit of an issue reaches the run of its ticket once; the factory's own edit reaches nobody.

The ingest entry point, the registry, the reaction, the shared steer route and the brief run for real on stored sample
payloads; only the live worker is faked.
"""

from typing import Any
from unittest.mock import MagicMock, patch

from django.test import override_settings

from teatree.agents.live_client import LiveOfflineError
from teatree.agents.prompt import build_task_prompt
from teatree.core.answering.owner_actions import _PREPARE
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.issue_description import description_digest, write_issue_description
from teatree.core.modelkit.owner_action import OwnerActionKind, read_action
from teatree.core.models import DeferredQuestion, IncomingEvent, Session, SessionCommand, Task, Ticket
from teatree.core.views._gitlab_poll_payload import issue_payload
from teatree.core.views._gitlab_record import gitlab_ingestion_record
from teatree.core.views._webhook_persistence import ingest
from tests.teatree_loop.scanners.event_reactions._merge_request_events import (
    ISSUE_URL,
    PROJECT,
    MergeRequestEventCase,
    delivered,
)

ISSUE_PROJECT = {"id": 101, "path_with_namespace": PROJECT}
BEFORE = "Show the delivery date.\nKeep the label."
AFTER = "Show the delivery date with weekday.\nKeep the label."
LATER = "Show the delivery date with weekday and time.\nKeep the label."


def issue_webhook(description: str, *, previous: str | None = None, updated: str = "2026-11-27 10:00:00 UTC") -> Any:
    payload: dict[str, Any] = {
        "object_kind": "issue",
        "user": {"username": "colleague"},
        "project": ISSUE_PROJECT,
        "object_attributes": {
            "iid": 1,
            "action": "update",
            "description": description,
            "updated_at": updated,
            "url": ISSUE_URL,
        },
    }
    if previous is not None:
        payload["changes"] = {"description": {"previous": previous, "current": description}}
    return delivered(payload)


def issue_poll(description: str, *, updated: str = "2026-11-27T10:00:00.000Z") -> Any:
    issue = {"iid": 1, "state": "opened", "description": description, "updated_at": updated, "web_url": ISSUE_URL}
    return gitlab_ingestion_record(
        issue_payload(ISSUE_PROJECT, issue, action="update"),
        delivery_id="",
        event_header="",
        origin=IncomingEvent.Origin.POLL,
        occurred_at=None,
    )


class FakeLive:
    def __init__(self, *sessions: dict[str, Any]) -> None:
        self.rows = list(sessions)
        self.sent: list[tuple[int, str, str]] = []
        self.unreachable: dict[str, str] = {}
        self.sockets: list[str] = ["worker-1"]
        self.answering = True

    def workers(self) -> list[str]:
        return self.sockets

    def sessions(self) -> list[dict[str, Any]]:
        if not self.answering:
            msg = "no live worker answered on this host"
            raise LiveOfflineError(msg)
        return self.rows

    def steer(self, task: int, text: str, *, command_id: str, wait: float) -> dict[str, Any]:
        _ = wait
        self.sent.append((task, text, command_id))
        return {"outcome": "accepted_current_turn", "code": None, "accepted_at": "2026-11-27T10:00:01Z"}

    follow_up = pause = steer


@override_settings(FACTORY_HANDLE_EVENTS_IN_PROCESS=True)
class DescriptionEditCase(MergeRequestEventCase):
    def setUp(self) -> None:
        super().setUp()
        self.session = Session.objects.create(ticket=self.ticket)
        self.live = FakeLive()
        self.enterContext(patch("teatree.loop.ticket_steer.LiveClient", return_value=self.live))
        self.writers = {"colleague"}
        host = MagicMock(spec=CodeHostBackend)
        host.repo_for_issue_url.return_value = PROJECT
        host.may_write_repository.side_effect = lambda *, repo, login: repo == PROJECT and login in self.writers
        self.enterContext(patch("teatree.core.issue_writes.held_description.code_host_for_url", return_value=host))

    def task(self, status: str) -> Task:
        task = Task.objects.create(ticket=self.ticket, session=self.session, phase="coding")
        Task.objects.filter(pk=task.pk).update(status=status)
        task.refresh_from_db()
        return task

    def running(self, task: Task) -> None:
        self.live.rows = [{"task": task.pk, "ticket": self.ticket.pk, "state": "running", "steerable": True}]

    def known(self, description: str) -> None:
        self.ticket.merge_extra(set_keys={"issue_description_sha": description_digest(description)})


class TestARunningTask(DescriptionEditCase):
    def test_gets_the_changed_lines_inside_the_untrusted_data_fence_and_a_recorded_receipt(self) -> None:
        task = self.task(Task.Status.CLAIMED)
        self.running(task)
        self.known(BEFORE)

        ingest(issue_webhook(AFTER, previous=BEFORE))

        ((sent_task, text, command_id),) = self.live.sent
        assert sent_task == task.pk
        assert command_id.startswith("forge:gitlab:101:issue:1:update:")
        assert "-Show the delivery date." in text
        assert "+Show the delivery date with weekday." in text
        command = SessionCommand.objects.get()
        assert (command.task_id, command.outcome, command.accepted_at) == (
            task.pk,
            "accepted_current_turn",
            "2026-11-27T10:00:01Z",
        )

    def test_the_same_change_by_webhook_and_poll_is_delivered_once(self) -> None:
        self.running(self.task(Task.Status.CLAIMED))
        self.known(BEFORE)

        ingest(issue_webhook(AFTER, previous=BEFORE))
        self.deliver(issue_poll(AFTER))

        assert len(self.live.sent) == 1

    def test_an_edit_larger_than_the_cap_is_a_notice_with_the_address_and_no_text(self) -> None:
        self.running(self.task(Task.Status.CLAIMED))
        long = "\n".join(f"line {number}" for number in range(2000))

        ingest(issue_webhook(long, previous=BEFORE))

        ((_, text, _),) = self.live.sent
        assert ISSUE_URL in text
        assert "line 1999" not in text


class TestAPendingTask(DescriptionEditCase):
    def test_holds_the_change_as_a_queued_command_its_next_brief_renders(self) -> None:
        task = self.task(Task.Status.PENDING)

        ingest(issue_webhook(AFTER, previous=BEFORE))

        command = SessionCommand.objects.get()
        assert (command.task_id, command.outcome) == (task.pk, "queued")
        assert "+Show the delivery date with weekday." in build_task_prompt(task)


class TestNoLiveWorker(DescriptionEditCase):
    def test_with_no_worker_running_at_all_the_change_goes_to_the_next_brief_or_the_context(self) -> None:
        self.live.answering = False
        self.live.sockets = []
        task = self.task(Task.Status.PENDING)

        ingest(issue_webhook(AFTER, previous=BEFORE))

        assert SessionCommand.objects.get().task_id == task.pk

    def test_with_a_worker_that_does_not_answer_the_delivery_fails_so_that_it_is_retried(self) -> None:
        self.live.answering = False
        self.running(self.task(Task.Status.CLAIMED))

        ingest(issue_webhook(AFTER, previous=BEFORE))

        (row,) = IncomingEvent.objects.all()
        assert (row.processed_at, row.attempts) == (None, 1)
        assert not SessionCommand.objects.exists()


class TestNoTask(DescriptionEditCase):
    def test_the_change_is_appended_once_to_the_ticket_context(self) -> None:
        ingest(issue_webhook(AFTER, previous=BEFORE))
        ingest(issue_webhook(AFTER, previous=BEFORE))

        self.ticket.refresh_from_db()
        assert self.ticket.context.count("+Show the delivery date with weekday.") == 1
        assert not SessionCommand.objects.exists()


class TestWhatIsNotAnEdit(DescriptionEditCase):
    def test_a_description_the_factory_wrote_is_delivered_to_nobody(self) -> None:
        task = self.task(Task.Status.CLAIMED)
        self.running(task)
        host = type("Host", (), {"update_issue": lambda self, *, issue_url, body: {"id": 1}})()

        write_issue_description(host, issue_url=ISSUE_URL, body=AFTER)
        ingest(issue_webhook(AFTER, previous=BEFORE))
        self.deliver(issue_poll(AFTER, updated="2026-11-27T10:05:00.000Z"))

        assert self.live.sent == []
        assert not SessionCommand.objects.exists()

    def test_two_descriptions_the_factory_wrote_before_either_delivery_was_handled_are_delivered_to_nobody(
        self,
    ) -> None:
        self.running(self.task(Task.Status.CLAIMED))
        host = type("Host", (), {"update_issue": lambda self, *, issue_url, body: {"id": 1}})()

        write_issue_description(host, issue_url=ISSUE_URL, body=AFTER)
        write_issue_description(host, issue_url=ISSUE_URL, body=LATER)
        ingest(issue_webhook(AFTER, previous=BEFORE))
        ingest(issue_webhook(LATER, previous=AFTER, updated="2026-11-27 10:00:05 UTC"))

        assert self.live.sent == []

    def test_a_person_editing_after_the_factory_wrote_is_still_delivered(self) -> None:
        self.running(self.task(Task.Status.CLAIMED))
        host = type("Host", (), {"update_issue": lambda self, *, issue_url, body: {"id": 1}})()

        write_issue_description(host, issue_url=ISSUE_URL, body=AFTER)
        ingest(issue_webhook(LATER, previous=AFTER))

        ((_, text, _),) = self.live.sent
        assert "+Show the delivery date with weekday and time." in text

    def test_the_first_sight_of_an_issue_by_poll_only_remembers_its_description(self) -> None:
        self.running(self.task(Task.Status.CLAIMED))

        self.deliver(issue_poll(BEFORE))

        assert self.live.sent == []
        self.ticket.refresh_from_db()
        assert self.ticket.extra["issue_description_sha"] == description_digest(BEFORE)

    def test_a_poll_that_finds_the_description_changed_names_no_editor_so_the_change_is_held(self) -> None:
        self.running(self.task(Task.Status.CLAIMED))
        self.known(BEFORE)

        self.deliver(issue_poll(AFTER))
        self.deliver(issue_poll(AFTER, updated="2026-11-27T10:05:00.000Z"))

        ((_, text, _),) = self.live.sent
        assert "goes on with the text it was admitted with" in text
        assert DeferredQuestion.objects.count() == 1

    def test_an_issue_no_ticket_follows_sends_nothing(self) -> None:
        Ticket.objects.all().update(issue_url="https://gitlab.com/team/project/-/issues/99")
        self.running(self.task(Task.Status.CLAIMED))

        ingest(issue_webhook(AFTER, previous=BEFORE))

        assert self.live.sent == []


class TestAChangeByWhoeverMayNotWriteToTheRepository(DescriptionEditCase):
    def setUp(self) -> None:
        super().setUp()
        self.writers.clear()
        self.known(BEFORE)
        self.running(self.task(Task.Status.CLAIMED))

    def _accept(self, card: DeferredQuestion) -> str:
        action = read_action(card.evidence)
        assert action is not None
        assert action["kind"] == OwnerActionKind.ISSUE_EDIT
        return _PREPARE[OwnerActionKind.ISSUE_EDIT](card, action, "gitlab:amy")()

    def test_the_run_goes_on_with_the_admitted_text_and_one_card_asks_an_admin(self) -> None:
        ingest(issue_webhook(AFTER, previous=BEFORE))

        ((_, text, _),) = self.live.sent
        assert BEFORE in text
        assert "with weekday" not in text
        self.ticket.refresh_from_db()
        assert "with weekday" not in self.ticket.context
        assert self.ticket.extra["issue_description_sha"] == description_digest(BEFORE)
        assert DeferredQuestion.objects.get().audience == DeferredQuestion.Audience.ADMIN_QUESTION

    def test_a_second_change_never_passes_the_first_off_as_the_admitted_text(self) -> None:
        ingest(issue_webhook(AFTER, previous=BEFORE))
        ingest(issue_webhook(LATER, previous=AFTER, updated="2026-11-27 11:00:00 UTC"))

        assert "with weekday" not in self.live.sent[-1][1]
        assert DeferredQuestion.objects.count() == 2

    def test_an_admins_yes_takes_the_change_in_and_only_the_newest(self) -> None:
        ingest(issue_webhook(AFTER, previous=BEFORE))
        first = DeferredQuestion.objects.get()
        ingest(issue_webhook(LATER, previous=AFTER, updated="2026-11-27 11:00:00 UTC"))
        newest = DeferredQuestion.objects.exclude(pk=first.pk).get()

        with self.assertRaisesRegex(Exception, "changed again"):
            self._accept(first)
        assert "counts for the work" in self._accept(newest)

        self.ticket.refresh_from_db()
        assert self.ticket.extra["issue_description_sha"] == description_digest(LATER)
        assert "read it again and work from it" in self.ticket.context

    def test_a_ticket_nobody_has_started_takes_the_change_before_its_start_is_judged(self) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(state=Ticket.State.NOT_STARTED)

        ingest(issue_webhook(AFTER, previous=BEFORE))

        assert not DeferredQuestion.objects.exists()
        assert "+Show the delivery date with weekday." in self.live.sent[0][1]
