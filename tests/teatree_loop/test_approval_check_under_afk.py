"""Under the afk preset the bot adds the green check to the owner's request after the linked MRs merge.

The approvals arrive as recorded GitLab events, as the check needs.
Slack and the forge are faked; the preset rows, the on-behalf gate, the egress and the re-read run for real.
"""

from unittest.mock import patch

from django.test import TestCase

from teatree.backends.slack.dm_history import read_single_message
from teatree.core.models import BroadcastObservation, ModeOverride, ScannedBroadcast
from teatree.loop.review_request_tracker import record_review_request_post
from teatree.loop.scanners.slack_broadcasts import SlackBroadcastsScanner
from teatree.loops.preset_seed import seed_default_presets_and_schedules
from tests._forge_heads import forge_shows
from tests._send_gate import allow_slack_channels
from tests.teatree_loop.test_incoming_event_handling_gitlab import (
    BOT,
    CHANNEL,
    IIDS,
    PROJECT,
    TS,
    URLS,
    FakeForge,
    FakeSlack,
    _users,
)


class TestTheApprovalCheckUnderAfk(TestCase):
    def setUp(self) -> None:
        seed_default_presets_and_schedules()
        ModeOverride.objects.set_override("afk", reason="the preset this test exercises")
        allow_slack_channels(CHANNEL)
        self.slack = FakeSlack(
            message={"type": "message", "user": "U0OWNER", "ts": TS, "text": "please review " + " and ".join(URLS)}
        )
        self.forge = FakeForge(approved=dict.fromkeys(URLS, True))
        self.scanner = SlackBroadcastsScanner(
            backend=self.slack, channels=[CHANNEL], fetch_channel_history=self.slack.history, classify_mrs=self.forge
        )

    def our_review_request(self) -> None:
        for url in URLS:
            record_review_request_post(
                mr_url=url, slack_channel_id=CHANNEL, slack_thread_ts=TS, overlay=""
            ).mark_posted_here()
        forge_shows(*URLS, approved=True)

    def test_the_check_waits_for_every_linked_merge(self) -> None:
        self.our_review_request()

        self.scanner.recheck_messages_naming(PROJECT, IIDS[0])
        assert self.slack.wire == []
        self.forge.merged_urls.update(URLS[:-1])
        self.scanner.recheck_messages_naming(PROJECT, IIDS[0])
        assert self.slack.wire == []

        self.forge.merged_urls.add(URLS[-1])
        self.scanner.recheck_messages_naming(PROJECT, IIDS[-1])

        assert _users(self.slack.message, "white_check_mark") == [BOT]
        assert self.slack.wire == [("reactions.add", "white_check_mark")]

    def test_an_older_message_slack_answers_for_the_request_decides_nothing(self) -> None:
        self.our_review_request()
        older = {**self.slack.message, "user": "U0PEER", "ts": "1794590000.000100"}
        with patch.object(
            self.slack,
            "fetch_message",
            side_effect=lambda *, channel, ts: read_single_message(
                get=lambda *_: {"ok": True, "messages": [older]}, channel=channel, ts=ts
            ),
        ):
            self.scanner.recheck_messages_naming(PROJECT, IIDS[0])

        assert self.slack.wire == []

    def test_a_message_that_is_not_our_review_request_gets_no_check(self) -> None:
        ScannedBroadcast.record(
            BroadcastObservation(channel=CHANNEL, slack_ts=TS, mr_urls=list(URLS), classification="pending")
        )

        self.scanner.recheck_messages_naming(PROJECT, IIDS[0])

        assert self.slack.wire == []
