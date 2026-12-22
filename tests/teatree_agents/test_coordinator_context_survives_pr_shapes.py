from unittest.mock import patch

from django.test import TestCase

from teatree.agents.coordinating_phase_block import coordinating_phase_lines
from teatree.agents.coordinator_context import guarded_section, handoff_text
from teatree.agents.coordinator_recent_work import REFERENT_RULE_LINES, recent_pull_request_lines
from teatree.core.models import PullRequest, Session, Task, TaskAttempt, Ticket

OVERLAY = "t3-teatree"
URL = "https://gitlab.com/example-group/tooling/example-factory/-/merge_requests/700"
OTHER_URL = "https://gitlab.com/example-group/tooling/example-factory/-/merge_requests/701"


def _open_pull_request(prs: object, *, title: str = "ticket title") -> None:
    ticket = Ticket.objects.create(
        overlay=OVERLAY,
        state=Ticket.State.PR_OPENED,
        issue_url="https://gitlab.com/example-group/tooling/example-factory/-/work_items/700",
        extra={"issue_title": title, "prs": prs},
    )
    PullRequest.objects.create(ticket=ticket, overlay=OVERLAY, url=URL, repo="example-factory", iid="700")


def _coordinating_task(conversation: Ticket | None = None) -> Task:
    conversation = conversation or Ticket.objects.create(overlay=OVERLAY, state=Ticket.State.NOT_STARTED)
    return Task.objects.create(
        ticket=conversation,
        session=Session.objects.create(ticket=conversation, agent_id="coordinating"),
        phase="coordinating",
        status=Task.Status.CLAIMED,
        execution_reason="[question] Owner Slack message",
        slack_origin={"asker_level": "admin"},
    )


def _text() -> str:
    return "\n".join(recent_pull_request_lines(OVERLAY))


class TestTheOpenPullRequestLineReadsTheRecordedTitle(TestCase):
    def test_a_map_from_url_to_payload_gives_the_title_the_forge_sync_recorded(self) -> None:
        _open_pull_request({URL: {"url": URL, "title": "fix(coordinator): the recorded title"}})

        assert "fix(coordinator): the recorded title" in _text()

    def test_a_plain_string_among_the_payloads_is_ignored_and_the_ticket_title_is_used(self) -> None:
        _open_pull_request({OTHER_URL: OTHER_URL, URL: "not a payload"}, title="the ticket title")

        text = _text()

        assert "the ticket title" in text
        assert "PR example-factory#700" in text

    def test_a_value_that_is_not_a_map_falls_back_to_the_ticket_title_and_a_list_is_not_read(self) -> None:
        for shape in ("a string", 3, None, [{"url": URL, "title": "titled in a list"}]):
            with self.subTest(shape=shape):
                PullRequest.objects.all().delete()
                Ticket.objects.all().delete()
                _open_pull_request(shape, title="fallback title")

                text = _text()

                assert "fallback title" in text
                assert "titled in a list" not in text


def _brief_after(task: Task) -> str:
    return "\n".join(coordinating_phase_lines(task))


class TestACoordinatorContextSectionThatFailsDoesNotStopTheAnswer(TestCase):
    def test_a_malformed_earlier_reply_degrades_the_thread_section_only(self) -> None:
        earlier = _coordinating_task()
        TaskAttempt.objects.create(task=earlier, exit_code=0, result=["corrupt"])
        Task.objects.filter(pk=earlier.pk).update(status=Task.Status.COMPLETED)
        task = _coordinating_task(earlier.ticket)

        brief = _brief_after(task)

        assert "Thread so far: read failed: AttributeError:" in brief
        assert "PHASE: coordinating" in brief
        assert "Open work" in brief
        assert "FLEET SNAPSHOT" in brief
        assert all(rule in brief for rule in REFERENT_RULE_LINES if rule)

    def test_a_ticket_whose_extra_is_not_a_map_is_listed_in_open_work_by_its_own_title(self) -> None:
        task = _coordinating_task()
        Ticket.objects.create(
            overlay=OVERLAY,
            state=Ticket.State.CODED,
            issue_url="https://gitlab.com/example-group/tooling/example-factory/-/work_items/701",
            short_description="Count the widgets",
            extra=["corrupt"],
        )

        brief = _brief_after(task)

        assert "Count the widgets" in brief
        assert "Open work: read failed" not in brief

    def test_an_open_work_row_that_fails_to_read_degrades_the_open_work_section_only(self) -> None:
        task = _coordinating_task()
        Ticket.objects.create(
            overlay=OVERLAY,
            state=Ticket.State.CODED,
            issue_url="https://gitlab.com/example-group/factory-group/example-factory/-/work_items/701",
        )

        with patch("teatree.agents.coordinator_context.listed_ticket_title", side_effect=AttributeError("row")):
            brief = _brief_after(task)

        assert "Open work: read failed: AttributeError:" in brief
        assert "Thread so far:" in brief
        assert "FLEET SNAPSHOT" in brief
        assert "PHASE: coordinating" in brief

    def test_a_pull_request_on_a_ticket_whose_extra_is_not_a_map_is_listed_by_its_ticket_title(self) -> None:
        task = _coordinating_task()
        ticket = Ticket.objects.create(
            overlay=OVERLAY, state=Ticket.State.PR_OPENED, short_description="Count the widgets", extra=["corrupt"]
        )
        PullRequest.objects.create(ticket=ticket, overlay=OVERLAY, url=URL, repo="example-factory", iid="700")

        brief = _brief_after(task)

        assert "Count the widgets" in brief
        assert "Recent pull requests: read failed" not in brief

    def test_a_pull_request_row_that_fails_to_read_degrades_the_pull_request_section_only(self) -> None:
        task = _coordinating_task()
        ticket = Ticket.objects.create(overlay=OVERLAY, state=Ticket.State.PR_OPENED)
        PullRequest.objects.create(ticket=ticket, overlay=OVERLAY, url=URL, repo="example-factory", iid="700")

        with patch("teatree.agents.coordinator_recent_work._title", side_effect=AttributeError("row")):
            brief = _brief_after(task)

        assert "Recent pull requests: read failed: AttributeError:" in brief
        assert "Thread so far:" in brief
        assert "FLEET SNAPSHOT" in brief
        assert "PHASE: coordinating" in brief

    def test_a_malformed_conversation_ticket_degrades_the_fleet_section_only(self) -> None:
        task = _coordinating_task()
        Ticket.objects.filter(pk=task.ticket_id).update(extra=["corrupt"])

        brief = _brief_after(task)

        assert "Fleet snapshot: read failed: AttributeError:" in brief
        assert "PHASE: coordinating" in brief
        assert "Thread so far:" in brief
        assert "Open work" in brief

    def test_a_malformed_conversation_ticket_does_not_stop_a_live_turn_reaching_the_session(self) -> None:
        task = _coordinating_task()
        Ticket.objects.filter(pk=task.ticket_id).update(extra=["corrupt"])

        turn = handoff_text(task, channel="", root="", sender="", message="check ticket 12")

        assert "The owner's message:" in turn
        assert "check ticket 12" in turn

    def test_a_section_that_raises_is_stated_with_its_error_and_the_others_return(self) -> None:
        def raising() -> tuple[str, ...]:
            msg = "boom"
            raise RuntimeError(msg)

        assert guarded_section("Label", raising) == ("Label: read failed: RuntimeError: boom",)
        assert guarded_section("Label", lambda: ("one", "two")) == ("one", "two")
