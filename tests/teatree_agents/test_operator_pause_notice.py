"""An operator pause is told as one paused run of one ticket, naming who paused it, never as a refused account."""

from datetime import timedelta
from unittest.mock import MagicMock, patch

from django.test import TestCase
from django.utils import timezone

from teatree.agents.live_control import COORDINATOR_PAUSER, pause_requester, pause_text
from teatree.agents.operator_pause_notice import UNNAMED_PAUSER, notice_text, operator_pause_reason, pauser_of
from teatree.agents.runner import HarnessOutcome, _outcome_failure
from teatree.core.factory.access_failure import announce_park, remind_open_failures
from teatree.core.factory.health_signal import HealthSignal
from teatree.core.models import Session, Task, Ticket
from teatree.core.models.known_issue import KnownIssue
from teatree.core.owner_dm.admin_post_contract import AdminMessage, problems

ISSUE = "https://gitlab.com/example-group/tooling/example-factory/-/work_items/911"
TITLE = "Settings nobody flips become constants in code"


def _paused_task(phase: str = "testing") -> Task:
    ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, issue_url=ISSUE, extra={"issue_title": TITLE})
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    task = Task.objects.create(ticket=ticket, session=session, phase=phase)
    task.claim(claimed_by="worker-A", lease_seconds=900)
    return task


def _pause(task: Task, by: str) -> None:
    outcome = HarnessOutcome(
        agent_text="half-way", result_message=None, stuck_reason="operator pause", paused=True, paused_by=by
    )
    _outcome_failure(task, outcome, phase=task.phase)


class TestThePauseNamesAnUntitledTicketByItsRequest(TestCase):
    def test_a_ticket_with_only_a_recorded_request_title_is_named_by_it(self) -> None:
        task = _paused_task()
        request = "https://gitlab.com/example-group/factory-group/example-factory/-/merge_requests/912"
        Ticket.objects.filter(pk=task.ticket_id).update(extra={"prs": {request: {"title": "Count the widgets"}}})
        task.refresh_from_db()

        text = notice_text(task, operator_pause_reason("Ada"))

        assert f"<{ISSUE}|Count the widgets>" in text
        assert "untitled" not in text


class TestThePauseNamesWhoAskedForIt(TestCase):
    def test_a_named_pause_round_trips_through_its_text(self) -> None:
        assert pause_requester(pause_text("Ada at the review desk")) == "Ada at the review desk"

    def test_a_bare_pause_names_nobody(self) -> None:
        assert pause_text("  ") == "pause"
        assert pause_requester("pause") == ""

    def test_the_reason_names_the_pauser_or_says_nobody_was_named(self) -> None:
        assert pauser_of(operator_pause_reason("the lane agent")) == "the lane agent"
        assert pauser_of(operator_pause_reason("")) == UNNAMED_PAUSER

    def test_the_parked_attempt_records_who_paused_the_run(self) -> None:
        task = _paused_task()
        with patch("teatree.agents.operator_pause_notice.notify_user_outcome"):
            _pause(task, COORDINATOR_PAUSER)

        attempt = task.attempts.order_by("-pk").first()
        assert attempt is not None
        assert attempt.error == operator_pause_reason(COORDINATOR_PAUSER)


class TestThePauseIsToldAsAPause(TestCase):
    def test_the_notice_names_the_run_the_ticket_and_who_paused_it_and_no_date(self) -> None:
        task = _paused_task()

        text = notice_text(task, operator_pause_reason("Ada"))

        assert text.startswith("Paused by Ada: the testing run of ")
        assert f"<{ISSUE}|{TITLE}>" in text
        assert "account" not in text
        assert "2036" not in text

    def test_the_notice_keeps_every_rule_of_a_message_to_an_admin(self) -> None:
        text = notice_text(_paused_task(), operator_pause_reason("Ada"))

        assert problems(AdminMessage(channel="C0ADMINCARDS", text=text)) == []

    def test_a_pause_sends_one_notice_and_opens_no_access_failure(self) -> None:
        task = _paused_task()
        sent = MagicMock()
        with patch("teatree.agents.operator_pause_notice.notify_user_outcome", sent):
            _pause(task, "Ada")

        [call] = sent.call_args_list
        assert call.args[0].startswith("Paused by Ada:")
        assert not KnownIssue.objects.open().filter(kind="access_refused").exists()

    def test_the_access_failure_path_refuses_to_announce_an_operator_pause(self) -> None:
        announce_park(operator_pause_reason("Ada"), not_before=timezone.now() + timedelta(days=3650))

        assert not KnownIssue.objects.open().filter(kind="access_refused").exists()

    def test_an_old_pause_alert_is_closed_instead_of_reminded(self) -> None:
        summary = (
            "The model provider refused a run (operator_paused: paused by the operator). Effect: the work on that "
            "lane waits and starts again at 2036-11-27 05:45 UTC. Fix: nothing."
        )
        KnownIssue.objects.record_reactive(
            HealthSignal(
                fingerprint="access-refused:old-pause",
                severity=KnownIssue.Severity.CRITICAL,
                kind="access_refused",
                summary=summary,
            )
        )

        assert remind_open_failures() == 0
        assert not KnownIssue.objects.open().filter(fingerprint="access-refused:old-pause").exists()
