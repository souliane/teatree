"""A GitLab merge-request event re-reads the forge and puts the green check on, or takes it off, every message.

Pub/Sub, the forge and Slack are faked; the scanner, the store, the drain, the handler and the egress run for real.
"""

import copy
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from django.test import TestCase

from teatree.core.backend_protocols import MessagingReadRefusedError
from teatree.core.models import BroadcastObservation, IncomingEvent, ReviewVerdict, ScannedBroadcast
from teatree.loop.incoming_event_handling import handle_incoming_event
from teatree.loop.scanners.gitlab_events import GitLabEventsScanner
from teatree.loop.scanners.incoming_events import IncomingEventsScanner
from teatree.loop.scanners.slack_broadcasts import MrState, SlackBroadcastsScanner
from teatree.types import RawAPIDict
from tests._forge_heads import forge_blockers, forge_shows
from tests._incoming_event_handlers import loop_row, preset_admitting
from tests._send_gate import allow_slack_channels
from tests.teatree_backends._fake_pubsub import SUBSCRIPTION, FakePubsub
from tests.teatree_core._on_behalf_gate_helpers import disable_on_behalf_gate

CHANNEL = "C0REVIEWS01"
TS = "1794598000.000100"
BOT = "U0FACTORYBOT"
COLLEAGUE = "U0COLLEAGUE"
PROJECT = "team/project"
IIDS = (60, 139, 140)
URLS = tuple(f"https://gitlab.example.com/{PROJECT}/-/merge_requests/{iid}" for iid in IIDS)


@pytest.fixture(autouse=True)
def _gate_off(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    disable_on_behalf_gate(tmp_path_factory, monkeypatch)
    monkeypatch.setattr("teatree.core.review.head_provenance.repo_is_internal", lambda *a, **k: False)


def _users(message: RawAPIDict, emoji: str) -> list[str]:
    return next((r["users"] for r in message.get("reactions", []) if r["name"] == emoji), [])


@dataclass
class FakeSlack:
    message: RawAPIDict
    wire: list[tuple[str, str]] = field(default_factory=list)
    user_id: str = "U0OWNER"
    removal_fails: Exception | None = None
    refused: tuple[str, str] = ("", "")

    def fetch_message(self, *, channel: str, ts: str) -> RawAPIDict:
        if (channel, ts) == self.refused:
            method = "conversations.history"
            raise MessagingReadRefusedError(method, channel, "not_in_channel")
        return copy.deepcopy(self.message) if (channel, ts) == (CHANNEL, TS) else {}

    def reacted_message(self, *, channel: str, ts: str) -> RawAPIDict:
        return self.fetch_message(channel=channel, ts=ts)

    def history(self, *, channel: str) -> list[RawAPIDict]:
        return [self.fetch_message(channel=channel, ts=TS)]

    def react_routed(self, *, channel: str, ts: str, emoji: str, as_bot: bool = False) -> RawAPIDict:
        del channel, ts, as_bot
        reactions = self.message.setdefault("reactions", [])
        if any(r["name"] == emoji and r["users"] for r in reactions):
            return {"ok": False, "error": "already_reacted"}
        self.wire.append(("reactions.add", emoji))
        reactions.append({"name": emoji, "users": [BOT], "count": 1})
        return {"ok": True}

    def react(self, *, channel: str, ts: str, emoji: str) -> RawAPIDict:
        return self.react_routed(channel=channel, ts=ts, emoji=emoji)

    @staticmethod
    def own_reactions_as_bot(channel: str) -> bool:
        del channel
        return True

    @staticmethod
    def has_own_reaction(message: RawAPIDict, emoji: str) -> bool:
        return BOT in _users(message, emoji)

    def remove_own_reaction_routed(self, *, channel: str, ts: str, emoji: str) -> RawAPIDict:
        del channel, ts
        if self.removal_fails is not None:
            raise self.removal_fails
        self.wire.append(("reactions.remove", emoji))
        for reaction in self.message.get("reactions", []):
            if reaction["name"] == emoji and BOT in reaction["users"]:
                reaction["users"].remove(BOT)
        self.message["reactions"] = [r for r in self.message.get("reactions", []) if r["users"]]
        return {"ok": True}

    def fetch_mentions(self, *, since: str = "") -> list[RawAPIDict]:
        del since
        return []

    def fetch_reactions(self, *, since: str = "") -> list[RawAPIDict]:
        del since
        return []

    def post_message(self, *, channel: str, text: str, thread_ts: str = "") -> RawAPIDict:
        del channel, text, thread_ts
        return {}

    def post_reply(self, *, channel: str, ts: str, text: str) -> RawAPIDict:
        del channel, ts, text
        return {}

    def open_dm(self, user_id: str) -> str:
        del user_id
        return ""

    def get_permalink(self, *, channel: str, ts: str) -> str:
        return f"https://slack.example/{channel}/p{ts}"

    def resolve_user_id(self, handle: str) -> str:
        del handle
        return ""

    @staticmethod
    def auth_test() -> RawAPIDict:
        return {"ok": True, "user_id": BOT}


@dataclass
class FakeForge:
    """The classifier's formal approval, and whether that approval came after the last push to the head."""

    approved: dict[str, bool]
    pushed_since_approval: set[str] = field(default_factory=set)
    blockers_posted: int = 1
    merged_urls: set[str] = field(default_factory=set)

    def __call__(self, urls: Sequence[str]) -> list[MrState]:
        for url in urls:
            if self.approved[url] is not None:
                forge_shows(
                    url,
                    approved=self.approved[url] and url not in self.pushed_since_approval,
                    merged=url in self.merged_urls,
                )
                forge_blockers(url, posted=self.blockers_posted)
        return [
            MrState(url=url, merged=url in self.merged_urls, approved=self.approved[url], author_username="alice")
            for url in urls
        ]


def _merge_request_event(iid: int, action: str, *, head: str = "") -> dict[str, Any]:
    return {
        "object_kind": "merge_request",
        "user": {"id": 22, "username": "colleague"},
        "project": {"id": 101, "path_with_namespace": PROJECT, "web_url": f"https://gitlab.example.com/{PROJECT}"},
        "object_attributes": {
            "iid": iid,
            "action": action,
            "author_id": 11,
            "last_commit": {"id": head or f"head-{iid}"},
        },
    }


class TestTheCheckFollowsTheForge(TestCase):
    def setUp(self) -> None:
        loop_row("review")
        loop_row("inbox")
        preset_admitting("review", admitted=True, also=("inbox",))
        allow_slack_channels(CHANNEL)
        self.pubsub = FakePubsub()
        self.enterContext(self.pubsub.installed())
        text = "please review " + " and ".join(URLS)
        self.slack = FakeSlack(
            message={
                "type": "message",
                "user": COLLEAGUE,
                "ts": TS,
                "text": text,
                "reactions": [
                    {"name": "eyes", "users": [BOT], "count": 1},
                    {"name": "question", "users": [BOT], "count": 1},
                    {"name": "white_check_mark", "users": [BOT], "count": 1},
                ],
            }
        )
        forge_shows(*URLS, reviewed_by_factory=True, verdict=ReviewVerdict.Verdict.HOLD)
        self.forge = FakeForge(approved={URLS[0]: False, URLS[1]: False, URLS[2]: True})
        self.scanner = SlackBroadcastsScanner(
            backend=self.slack,
            channels=[CHANNEL],
            fetch_channel_history=self.slack.history,
            classify_mrs=self.forge,
        )
        self.enterContext(patch("teatree.loop.incoming_event_handling.broadcast_scanners", return_value=[self.scanner]))
        ScannedBroadcast.record(
            BroadcastObservation(channel=CHANNEL, slack_ts=TS, mr_urls=list(URLS), classification="pending")
        )

    def deliver(self, iid: int, action: str, *, webhook_id: str, head: str = "") -> None:
        self.pubsub.publish_gitlab(_merge_request_event(iid, action, head=head), webhook_id=webhook_id)
        GitLabEventsScanner(subscription=SUBSCRIPTION, token_source=self.pubsub.token_source).scan()
        IncomingEventsScanner(runner=handle_incoming_event).scan()

    def check_users(self) -> list[str]:
        return _users(self.slack.message, "white_check_mark")

    def test_a_colleague_approval_of_one_mr_of_three_takes_the_unearned_check_off(self) -> None:
        self.deliver(IIDS[2], "approved", webhook_id="wh-1")

        assert self.check_users() == []
        assert self.slack.wire == [("reactions.remove", "white_check_mark")]

    def test_the_last_approval_puts_the_check_on(self) -> None:
        self.deliver(IIDS[2], "approved", webhook_id="wh-1")
        self.forge.approved[URLS[0]] = True
        self.deliver(IIDS[0], "approved", webhook_id="wh-2")
        assert self.check_users() == []

        self.forge.approved[URLS[1]] = True
        self.deliver(IIDS[1], "approved", webhook_id="wh-3")

        assert self.check_users() == [BOT]

    def approve_all(self) -> None:
        self.forge.approved.update(dict.fromkeys(URLS, True))
        for number, iid in enumerate(IIDS):
            self.deliver(iid, "approved", webhook_id=f"wh-approve-{number}")

    def test_a_push_that_resets_an_approval_takes_the_check_off_and_re_approval_puts_it_back(self) -> None:
        self.approve_all()
        assert self.check_users() == [BOT]

        self.forge.approved[URLS[1]] = False
        self.deliver(IIDS[1], "update", webhook_id="wh-2")
        assert self.check_users() == []

        self.forge.approved[URLS[1]] = True
        self.deliver(IIDS[1], "approved", webhook_id="wh-3")
        assert self.check_users() == [BOT]

    def test_a_new_head_takes_off_a_check_the_forge_still_counts_as_approved(self) -> None:
        self.approve_all()
        assert self.check_users() == [BOT]

        self.forge.pushed_since_approval.add(URLS[0])
        self.deliver(IIDS[0], "update", webhook_id="wh-push", head="pushed-head")

        assert self.check_users() == []

    def test_a_check_already_on_an_approved_message_gets_no_second_one(self) -> None:
        self.forge.approved.update(dict.fromkeys(URLS, True))

        self.scanner.recheck_messages_naming(PROJECT, IIDS[0])

        assert self.check_users() == [BOT]
        assert ("reactions.add", "white_check_mark") not in self.slack.wire

    def test_eyes_and_question_stay_until_every_mr_is_approved_then_come_off(self) -> None:
        self.deliver(IIDS[2], "approved", webhook_id="wh-1")
        assert _users(self.slack.message, "eyes") == [BOT]
        assert _users(self.slack.message, "question") == [BOT]

        self.forge.approved.update(dict.fromkeys(URLS, True))
        self.deliver(IIDS[0], "approved", webhook_id="wh-2")

        assert _users(self.slack.message, "eyes") == []
        assert _users(self.slack.message, "question") == []
        assert ("reactions.remove", "eyes") in self.slack.wire

    def settle_every_mr(self) -> None:
        self.forge.approved.update(dict.fromkeys(URLS, True))
        self.forge(URLS)

    def test_a_removal_the_transport_drops_is_logged_on_the_recheck_and_never_raised(self) -> None:
        self.slack.removal_fails = httpx.ReadTimeout("reactions.remove timed out")
        self.settle_every_mr()

        with self.assertLogs("teatree.loop.review_done_reactions", level="WARNING") as logs:
            self.scanner.recheck_messages_naming(PROJECT, IIDS[0])

        assert _users(self.slack.message, "eyes") == [BOT]
        assert any(CHANNEL in line and "ReadTimeout" in line for line in logs.output)

    def test_a_message_slack_refuses_to_read_is_logged_and_the_others_are_still_corrected(self) -> None:
        self.slack.refused = ("C0ELSEWHERE", "1794598400.000001")
        ScannedBroadcast.record(
            BroadcastObservation(
                channel="C0ELSEWHERE", slack_ts="1794598400.000001", mr_urls=[URLS[0]], classification="pending"
            )
        )

        with self.assertLogs("teatree.loop.scanners.slack_broadcasts", level="WARNING") as logs:
            self.scanner.recheck_messages_naming(PROJECT, IIDS[0])

        assert self.check_users() == []
        assert any("C0ELSEWHERE" in line and "not_in_channel" in line for line in logs.output)

    def test_a_removal_the_send_proxy_refuses_is_logged_on_the_scan_and_never_raised(self) -> None:
        allow_slack_channels("C0SOMEWHEREELSE")
        self.settle_every_mr()

        with self.assertLogs("teatree.loop.review_done_reactions", level="WARNING") as logs:
            self.scanner.scan()

        assert _users(self.slack.message, "eyes") == [BOT]
        assert ("reactions.remove", "eyes") not in self.slack.wire
        assert any(CHANNEL in line and "SendBlockedError" in line for line in logs.output)

    def test_a_rerun_of_the_same_event_is_a_no_op(self) -> None:
        self.deliver(IIDS[2], "approved", webhook_id="wh-1")
        wire = list(self.slack.wire)

        self.deliver(IIDS[2], "approved", webhook_id="wh-1")

        assert IncomingEvent.objects.count() == 1
        assert self.slack.wire == wire

    def test_a_colleagues_check_is_left_alone(self) -> None:
        self.slack.message["reactions"][2]["users"] = [COLLEAGUE]

        self.deliver(IIDS[2], "approved", webhook_id="wh-1")

        assert self.check_users() == [COLLEAGUE]
        assert self.slack.wire == []

    def test_an_approval_read_that_failed_never_takes_the_check_off(self) -> None:
        self.approve_all()
        self.forge.approved[URLS[0]] = None  # type: ignore[assignment]

        self.deliver(IIDS[0], "update", webhook_id="wh-2")

        assert self.check_users() == [BOT]
