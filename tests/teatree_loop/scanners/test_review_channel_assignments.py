"""A channel bot hands a merge request to the person in the request's thread; the factory records it as asked."""

import os
from collections.abc import Iterator
from functools import partial
from typing import Any
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.backends.slack.bot import SlackBotBackend
from teatree.colleague_review.review_handover import handed_over_link
from teatree.core.models import ReviewAssignment, ReviewIntent, ScanCursor, Ticket
from teatree.core.review.pr_open_state import read_admission_facts
from teatree.deployment_mode import MODE_SETTING
from teatree.loop.scanners.review_channel_assignments import ReviewChannelAssignmentScanner

PERSON = "U0PERSON"
OWN_VALUE = "xoxp-test"
CHANNEL = "C0REVIEWS"
MR = "https://gitlab.com/acme-group/widgets/-/merge_requests/7"
HANDOVER = {"app_id": "A0HANDOVER", "line": r"assigned to you: (?P<repo>[\w.-]+) !(?P<iid>\d+)", "group": "acme-group/"}


def _reply(**changed: str) -> dict[str, str]:
    return {
        "ts": f"{timezone.now().timestamp():.6f}",
        "app_id": HANDOVER["app_id"],
        "text": f"<@{PERSON}> assigned to you: widgets !7",
        **changed,
    }


class _Slack(SlackBotBackend):
    """The real backend of a bot that speaks only in its person's DM, with Slack's answers canned."""

    def __init__(self, replies: list[dict[str, str]], *, link: str = MR) -> None:
        super().__init__(
            bot_token="xoxb-test",
            user_token=OWN_VALUE,
            user_id=PERSON,
            dm_channel_id="D0PERSON",
            pinned_to_owner=True,
        )
        self.replies = replies
        self.root = {
            "ts": "1.000001",
            "user": "U0COLLEAGUE",
            "latest_reply": replies[-1]["ts"],
            "text": f"please review <{link}>",
        }
        self.read_with: list[str] = []

    def get(self, method: str, params: dict[str, str | int], *, token: str = "") -> dict[str, Any]:
        if method == "conversations.history":
            self.read_with.append(token)
        return {"ok": True, "messages": [dict(self.root)]}

    def fetch_thread_replies(self, *, channel: str, thread_ts: str) -> list[dict[str, str]]:
        _ = channel, thread_ts
        return [dict(reply) for reply in self.replies]


@pytest.fixture(autouse=True)
def _review_loop_running_and_merge_request_open() -> Iterator[None]:
    with (
        patch("teatree.loop.scanners.review_channel_assignments.review_loop_enabled", return_value=True),
        patch("teatree.backends.loader.pr_is_merged_or_closed", return_value=False),
    ):
        yield


def _scan(slack: _Slack) -> list[str]:
    scanner = ReviewChannelAssignmentScanner(
        slack,
        (CHANNEL,),
        partial(handed_over_link, handover=HANDOVER),
        overlay="acme",
    )
    with patch.object(slack._http, "post", return_value={"ok": True}):
        return [signal.kind for signal in scanner.scan()]


class TestAHandOverInAReviewThread(TestCase):
    def test_a_malformed_stored_cursor_resumes_from_the_pickup_window(self) -> None:
        ScanCursor.objects.read(f"handovers:{CHANNEL}", "broken")
        assert _scan(_Slack([_reply()])) == ["slack.review_intent"]

    def test_it_is_recorded_once_and_read_with_the_person_s_own_token(self) -> None:
        slack = _Slack([_reply()])

        assert _scan(slack) == ["slack.review_intent"]
        assert _scan(slack) == []

        [row] = ReviewAssignment.objects.all()
        assert (row.mr_url, row.user_id, row.trigger) == (MR, PERSON, ReviewAssignment.Trigger.ASSIGNED)
        assert set(slack.read_with) == {OWN_VALUE}

    def test_another_app_another_person_an_old_reply_or_another_request_records_nothing(self) -> None:
        for slack in (
            _Slack([_reply(app_id="A0SOMEONE")]),
            _Slack([_reply(text="<@U0OTHER> assigned to you: widgets !7")]),
            _Slack([_reply(ts="2.000001")]),
            _Slack([_reply(text=f"<@{PERSON}> assigned to you: widgets !8")]),
            _Slack([_reply()], link="https://gitlab.com/other-group/widgets/-/merge_requests/7"),
        ):
            assert _scan(slack) == []

        assert not ReviewAssignment.objects.exists()

    def test_asking_by_hand_afterwards_takes_the_row_over_and_a_second_hand_over_does_not(self) -> None:
        _scan(_Slack([_reply()]))
        asked = ReviewIntent(
            mr_url=MR, user_id=PERSON, channel=CHANNEL, slack_ts="3.0", trigger="mention", overlay="acme"
        )

        row = ReviewAssignment.record(asked)

        assert row is not None
        assert row.trigger == ReviewAssignment.Trigger.MENTION
        assert ReviewAssignment.record(asked) is None

    def test_it_counts_as_the_person_being_assigned_never_as_a_request_made_by_hand(self) -> None:
        _scan(_Slack([_reply()]))
        ticket = Ticket.objects.create(issue_url=MR, overlay="acme", role=Ticket.Role.REVIEWER)

        with patch("teatree.core.review.pr_open_state._is_own_merge_request", return_value=False):
            facts = read_admission_facts(ticket)

        assert (facts.assigned, facts.manual) == (True, False)
        with (
            patch.dict(os.environ, {MODE_SETTING: "personal"}),
            patch("teatree.core.review.pr_open_state._is_own_merge_request", return_value=False),
            patch("teatree.core.review.pr_open_state.get_overlay_for_ticket"),
            patch("teatree.core.review.pr_open_state.get_backend_provider") as provider,
        ):
            provider.return_value.get_code_host_for_url.return_value = None
            assert read_admission_facts(ticket).assigned
