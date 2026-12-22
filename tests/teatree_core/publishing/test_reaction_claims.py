"""What a Slack reaction tells people, and what has to back it.

A seen or working reaction on a message the factory received goes out in the afk posture as the bot. A
reviewed reaction goes out only when the factory's own review verdict is recorded at the merge request's current
head, an approved one only when the forge shows an approval given after the last push to that head, whatever the
posture. Slack and the forge are faked; the MCP tool, the egress, the posture and the judge run for real.
"""

from typing import Any
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from django.test import TestCase

from teatree.backends.slack.dm_history import read_single_message
from teatree.core.models import (
    BotPing,
    OutboundClaim,
    PendingChatInjection,
    PullRequest,
    ReviewRequestPost,
    ReviewVerdict,
    Ticket,
)
from teatree.core.publishing.reaction_claims import ReactionRefusal, already_said, forge_host, said_by
from teatree.loop.review_request_tracker import record_review_request_post
from teatree.mcp.server import build_server
from tests._forge_heads import forge_shows
from tests._send_gate import allow_slack_channels
from tests.teatree_core._on_behalf_gate_helpers import permit_on_behalf_gate, seed_forbidding_posture
from tests.teatree_mcp._call_tool_result import payloads
from tests.teatree_mcp.test_write_tools_wave2 import _SlackOverlay

ADMIN_CHANNEL = "C0ADMIN0001"
REVIEW_CHANNEL = "C0REVIEWS01"
ADMIN_TS = "1794598000.000100"
REQUEST_TS = "1794598300.000100"
PROJECT = "team/project"
IID = 60
MR_URL = f"https://gitlab.example.com/{PROJECT}/-/merge_requests/{IID}"
HEAD = "a" * 40
NEXT_HEAD = "b" * 40


class _Slack:
    user_id = "UOWNER"

    def __init__(self) -> None:
        self.route_token = "xoxp"
        self.reacted: list[dict[str, Any]] = []

    def fetch_message(self, *, channel: str, ts: str) -> dict[str, str]:
        return {"user": "UPEER", "ts": ts}

    @staticmethod
    def _is_self_dm(channel: str) -> bool:
        del channel
        return False

    def react_routed(self, *, channel: str, ts: str, emoji: str, as_bot: bool = False) -> dict[str, Any]:
        self.reacted.append({"channel": channel, "ts": ts, "emoji": emoji, "as_bot": as_bot})
        return {"ok": True, "channel": channel, "ts": ts}


def _react(slack: _Slack, *, channel: str, ts: str, emoji: str) -> dict[str, Any]:
    with (
        patch("teatree.mcp.services_slack._client", return_value=slack),
        patch("teatree.mcp.server.get_all_overlays", return_value={"a": _SlackOverlay()}),
    ):
        return payloads(
            async_to_sync(build_server().call_tool)("slack_react", {"channel": channel, "ts": ts, "emoji": emoji})
        )[0]


def test_an_unparsable_url_names_no_forge_host() -> None:
    assert forge_host("https://[not-a-host/x") == ""


def _factory_verdict(head: str) -> None:
    ReviewVerdict.objects.create(
        ticket=Ticket.objects.get_or_create(issue_url=MR_URL, defaults={"role": Ticket.Role.REVIEWER})[0],
        slug=PROJECT,
        pr_id=IID,
        reviewed_sha=head,
        verdict=ReviewVerdict.Verdict.MERGE_SAFE,
        reviewer_identity="cold-reviewer",
        reviewer_identity_normalized="cold-reviewer",
        blast_class="logic",
        gh_verify_result="green",
    )


class TestPermanentReactionRefusal(TestCase):
    def test_settling_a_refusal_again_preserves_the_original_reason_and_time(self) -> None:
        refusal = ReactionRefusal(REVIEW_CHANNEL, REQUEST_TS, "merge")
        refusal.record_permanent_refusal("is_archived")
        row = OutboundClaim.objects.get(idempotency_key=OutboundClaim.reaction_key(REVIEW_CHANNEL, REQUEST_TS, "merge"))
        settled = row.claim_ts
        refusal.record_permanent_refusal("channel_not_found", target_url=MR_URL)
        row.refresh_from_db()
        assert (refusal.recorded_error(), row.claim_ts, row.target_url) == ("is_archived", settled, MR_URL)


class TestSeenAndWorkingGoOutInAfk(TestCase):
    def setUp(self) -> None:
        seed_forbidding_posture()
        allow_slack_channels(ADMIN_CHANNEL)
        PendingChatInjection.objects.create(channel=ADMIN_CHANNEL, slack_ts=ADMIN_TS, user_id="U0ADMIN", text="go")
        self.slack = _Slack()

    def test_eyes_on_a_message_the_factory_received_goes_out_as_the_bot_without_a_receipt(self) -> None:
        result = _react(self.slack, channel=ADMIN_CHANNEL, ts=ADMIN_TS, emoji=":eyes:")

        assert result["ok"] is True, result
        assert self.slack.reacted == [{"channel": ADMIN_CHANNEL, "ts": ADMIN_TS, "emoji": "eyes", "as_bot": True}]
        assert not BotPing.objects.exists()

    def test_hammer_and_wrench_on_a_message_the_factory_received_goes_out(self) -> None:
        result = _react(self.slack, channel=ADMIN_CHANNEL, ts=ADMIN_TS, emoji="hammer_and_wrench")

        assert result["ok"] is True, result

    def test_eyes_on_a_message_the_factory_never_received_still_waits_for_approval(self) -> None:
        result = _react(self.slack, channel=ADMIN_CHANNEL, ts="1794598999.000900", emoji="eyes")

        assert "forbids acting on" in result["blocked"]
        assert self.slack.reacted == []

    def test_a_reaction_that_claims_nothing_keeps_the_afk_rule(self) -> None:
        result = _react(self.slack, channel=ADMIN_CHANNEL, ts=ADMIN_TS, emoji="tada")

        assert "forbids acting on" in result["blocked"]


@pytest.fixture
def _voice_permitted(monkeypatch: pytest.MonkeyPatch) -> None:
    permit_on_behalf_gate(monkeypatch)


@pytest.mark.usefixtures("_voice_permitted")
class TestReviewedAndApprovedNeedTheForgeAtTheHead(TestCase):
    def setUp(self) -> None:
        allow_slack_channels(REVIEW_CHANNEL, ADMIN_CHANNEL)
        record_review_request_post(
            mr_url=MR_URL, slack_channel_id=REVIEW_CHANNEL, slack_thread_ts=REQUEST_TS, overlay=""
        )
        self.slack = _Slack()

    def check(self) -> dict[str, Any]:
        return _react(self.slack, channel=REVIEW_CHANNEL, ts=REQUEST_TS, emoji="white_check_mark")

    def test_a_check_with_no_approval_after_the_last_push_is_refused_with_its_reason(self) -> None:
        forge_shows(MR_URL, approved=False, head=HEAD)

        result = self.check()

        assert result["ok"] is False
        assert f"the review of {PROJECT}#{IID} is seen at its current head" in result["blocked"]
        assert self.slack.reacted == []

    def test_an_approval_after_the_last_push_backs_the_check(self) -> None:
        forge_shows(MR_URL, approved=True)

        assert self.check()["ok"] is True

    def test_the_check_on_our_own_review_request_waits_for_the_merge(self) -> None:
        ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR)
        PullRequest.objects.create(
            ticket=ticket,
            repo=PROJECT,
            iid=str(IID),
            url=MR_URL,
            slack_url=f"https://team.slack.com/archives/{REVIEW_CHANNEL}/p{REQUEST_TS.replace('.', '')}",
        )
        forge_shows(MR_URL, approved=True)

        with patch.object(self.slack, "fetch_message", return_value={}):
            result = self.check()
        assert "the owner's merge request has not merged" in result["blocked"]
        assert self.slack.reacted == []

        forge_shows(MR_URL, approved=True, merged=True)
        assert self.check()["ok"] is True

    def test_hand_posted_roots_are_judged_by_their_author_and_linked_request(self) -> None:
        forge_shows(MR_URL, approved=True)
        for author, allowed in (("UOWNER", False), ("", False), ("UPEER", True)):
            with (
                self.subTest(author=author),
                patch.object(self.slack, "fetch_message", create=True, return_value={"user": author, "ts": REQUEST_TS}),
                patch.object(self.slack, "user_id", "UOWNER", create=True),
            ):
                assert self.check()["ok"] is allowed

    def test_a_history_result_from_an_older_message_cannot_authorize_the_check(self) -> None:
        forge_shows(MR_URL, approved=True)
        earlier = {"ts": ADMIN_TS, "user": "UPEER"}
        with patch.object(
            self.slack,
            "fetch_message",
            side_effect=lambda *, channel, ts: read_single_message(
                get=lambda *_: {"ok": True, "messages": [earlier]}, channel=channel, ts=ts
            ),
        ):
            assert self.check()["ok"] is False
        assert self.slack.reacted == []

    def test_publisher_evidence_stays_on_the_original_root(self) -> None:
        PullRequest.objects.create(
            ticket=Ticket.objects.create(role=Ticket.Role.AUTHOR), repo=PROJECT, iid=str(IID), url=MR_URL
        )
        post = ReviewRequestPost.objects.get(mr_url=MR_URL)
        post.mark_posted_here()
        forge_shows(MR_URL, approved=True)
        with patch.object(self.slack, "fetch_message", return_value={}):
            assert self.check()["ok"] is False

        moved = "1794598393.000100"
        tracked = {"mr_url": MR_URL, "slack_channel_id": REVIEW_CHANNEL, "overlay": ""}
        record_review_request_post(slack_thread_ts=REQUEST_TS, **tracked)
        post.refresh_from_db()
        assert post.posted_here
        record_review_request_post(slack_thread_ts=moved, **tracked)
        post.refresh_from_db()
        assert not post.posted_here
        assert _react(self.slack, channel=REVIEW_CHANNEL, ts=moved, emoji="white_check_mark")["ok"] is True

    def test_a_publisher_holding_a_stale_row_cannot_mark_the_replacement_root(self) -> None:
        post = ReviewRequestPost.objects.get(mr_url=MR_URL)
        moved = "1794598393.000100"
        record_review_request_post(mr_url=MR_URL, slack_channel_id=REVIEW_CHANNEL, slack_thread_ts=moved, overlay="")
        post.mark_posted_here()

        assert not ReviewRequestPost.objects.get(mr_url=MR_URL).posted_here

    def test_an_unreadable_forge_refuses_the_check(self) -> None:
        result = self.check()

        assert "could not be read from the forge" in result["blocked"]
        assert self.slack.reacted == []

    def test_upper_case_skin_tone_and_alias_spellings_read_as_the_approval(self) -> None:
        forge_shows(MR_URL, approved=False)
        for spelling in ("WHITE_CHECK_MARK", ":thumbsup::skin-tone-3:", "+1::skin-tone-2"):
            with self.subTest(spelling):
                assert (
                    "would read as approved"
                    in _react(self.slack, channel=REVIEW_CHANNEL, ts=REQUEST_TS, emoji=spelling)["blocked"]
                )

        forge_shows(MR_URL, approved=True)

        assert _react(self.slack, channel=REVIEW_CHANNEL, ts=REQUEST_TS, emoji=":ThumbsUp::skin-tone-4:")["ok"] is True
        assert self.slack.reacted[-1]["emoji"] == "+1"

    def test_a_question_mark_off_a_review_request_has_no_meaning_and_is_not_sent(self) -> None:
        result = _react(self.slack, channel=ADMIN_CHANNEL, ts="1794598999.000900", emoji="question")

        assert "no recorded meaning on this message" in result["blocked"]

    def test_an_unknown_emoji_is_never_sent(self) -> None:
        result = _react(self.slack, channel=REVIEW_CHANNEL, ts=REQUEST_TS, emoji="rocket")

        assert "no recorded meaning" in result["blocked"]
        assert self.slack.reacted == []

    def test_a_check_on_a_review_request_the_factory_also_received_still_needs_the_approval(self) -> None:
        PendingChatInjection.objects.create(channel=REVIEW_CHANNEL, slack_ts=REQUEST_TS, user_id="U0ADMIN", text="go")
        forge_shows(MR_URL, approved=False)

        result = self.check()

        assert "would read as approved" in result["blocked"]
        assert self.slack.reacted == []

    def test_a_merge_request_on_another_host_backs_nothing(self) -> None:
        forge_shows(f"https://gitlab.other.example/{PROJECT}/-/merge_requests/{IID}", approved=True)

        assert self.check()["ok"] is False

    def eyes(self) -> dict[str, Any]:
        return _react(self.slack, channel=REVIEW_CHANNEL, ts=REQUEST_TS, emoji="eyes")

    def test_eyes_on_a_review_request_with_no_factory_verdict_is_refused(self) -> None:
        forge_shows(MR_URL, head=HEAD)

        result = self.eyes()

        assert result["ok"] is False
        assert f"the review of {PROJECT}#{IID} is seen at its current head" in result["blocked"]

    def test_a_colleagues_approval_does_not_back_the_factorys_eyes(self) -> None:
        forge_shows(MR_URL, approved=True)

        assert self.eyes()["ok"] is False

    def test_eyes_with_a_factory_verdict_at_an_older_head_is_refused(self) -> None:
        _factory_verdict(HEAD)
        forge_shows(MR_URL, head=NEXT_HEAD)

        assert self.eyes()["ok"] is False

    def test_eyes_with_a_factory_verdict_at_the_current_head_goes_out(self) -> None:
        forge_shows(MR_URL, head=HEAD)
        _factory_verdict(HEAD)

        assert self.eyes()["ok"] is True
        assert self.slack.reacted == [{"channel": REVIEW_CHANNEL, "ts": REQUEST_TS, "emoji": "eyes", "as_bot": False}]

    def test_eyes_with_a_verdict_but_an_unreadable_head_is_refused(self) -> None:
        _factory_verdict(HEAD)

        assert "could not be read from the forge" in self.eyes()["blocked"]

    def test_a_thumbs_up_on_a_message_naming_no_merge_request_is_refused(self) -> None:
        result = _react(self.slack, channel=ADMIN_CHANNEL, ts="1794598999.000900", emoji="+1")

        assert result["ok"] is False
        assert "no merge request" in result["blocked"]

    def test_a_check_on_a_message_the_factory_received_means_done_and_goes_out(self) -> None:
        PendingChatInjection.objects.create(channel=ADMIN_CHANNEL, slack_ts=ADMIN_TS, user_id="U0ADMIN", text="go")

        assert _react(self.slack, channel=ADMIN_CHANNEL, ts=ADMIN_TS, emoji="white_check_mark")["ok"] is True


class TestWhoseCheckAlreadySaysIt(TestCase):
    """A colleague's check says the merge request is approved; only ours says that our own approval stands."""

    def test_a_colleagues_check_is_an_approval_already_said_but_not_said_by_us(self) -> None:
        message: dict[str, Any] = {"reactions": [{"name": "white_check_mark", "users": ["U0PEER"], "count": 1}]}

        assert already_said("white_check_mark", message, ("U0OWNER",), channel="C0REVIEWS", ts="1.0")
        assert not said_by("white_check_mark", message, ("U0OWNER",))

    def test_our_own_check_is_said_by_us_whatever_its_spelling(self) -> None:
        message: dict[str, Any] = {"reactions": [{"name": "white_check_mark", "users": ["U0OWNER"], "count": 1}]}

        assert said_by(":white_check_mark:", message, ("U0OWNER",))
        assert not said_by("white_check_mark", message, ("",))
