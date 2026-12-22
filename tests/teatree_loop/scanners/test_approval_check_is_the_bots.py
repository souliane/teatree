"""Under the present preset the green check is placed by the bot, so the bot can take it back.

Only the Slack HTTP boundary is faked, and it answers per token as Slack does; the preset rows, the gate,
the egress and the real backend's token routing run for real.
"""

import copy
from unittest.mock import patch

from django.test import TestCase

from teatree.backends.slack import http as slack_http
from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.colleague_actions import OUTCOME_REACTION_PREFIX
from teatree.core.models import ModeOverride, OnBehalfApproval, ScannedBroadcast
from teatree.core.models.on_behalf_approval import OnBehalfAudit
from teatree.loop.scanners.slack_broadcast_connect import OutcomeReactor
from teatree.loops.preset_seed import seed_default_presets_and_schedules
from teatree.types import APPROVAL_CHECK_EMOJI, RawAPIDict
from tests._forge_heads import forge_shows
from tests._send_gate import allow_slack_channels
from tests._slack_reaction_wire import FakeSlackWire
from tests.teatree_core._on_behalf_gate_helpers import seed_forbidding_posture

CHANNEL = "C0REVIEWS01"
TS = "1794598000.000100"
URL = "https://gitlab.example.com/team/project/-/merge_requests/60"


class TestTheApprovalCheckIsTheBots(TestCase):
    def setUp(self) -> None:
        seed_default_presets_and_schedules()
        ModeOverride.objects.set_override("present", reason="the preset this test exercises")
        allow_slack_channels(CHANNEL)
        self.receipt = self.enterContext(patch("teatree.core.on_behalf_egress.notify_user_on_behalf_post"))
        ScannedBroadcast.objects.create(channel=CHANNEL, slack_ts=TS, mr_urls=[URL])
        forge_shows(URL, approved=True, reviewed_by_factory=True)
        self.wire = FakeSlackWire(TS, message={"user": "U0COLLEAGUE"})
        self.enterContext(patch.object(slack_http.httpx, "post", self.wire))
        self.enterContext(patch.object(slack_http.httpx, "get", self.wire))
        self.reactor = OutcomeReactor(
            SlackBotBackend(bot_token="xoxb-bot", user_token="xoxp-user", user_id="U0ADMIN", dm_channel_id="D0SELF")
        )

    def sync(self, *, approved: bool) -> None:
        self.reactor.sync_approval_check(
            CHANNEL, TS, [approved], linked=1, message=copy.deepcopy(self.wire.message), target=URL
        )

    def test_the_bot_places_the_check_and_takes_it_back(self) -> None:
        self.sync(approved=True)
        assert self.wire.reactors() == ["U0FACTORYBOT"]

        self.sync(approved=False)

        assert self.wire.reactors() == []
        assert self.wire.calls == [("reactions.add", "U0FACTORYBOT"), ("reactions.remove", "U0FACTORYBOT")]

    def test_a_colleagues_check_already_there_means_the_factory_adds_none(self) -> None:
        self.wire.message["reactions"] = [{"name": APPROVAL_CHECK_EMOJI, "users": ["U0COLLEAGUE"]}]

        self.sync(approved=True)
        self.sync(approved=True)

        assert self.wire.calls == []
        assert self.wire.reactors() == ["U0COLLEAGUE"]

    def test_a_check_a_colleague_put_after_the_scan_read_is_not_doubled(self) -> None:
        scanned = copy.deepcopy(self.wire.message)
        self.wire.message["reactions"] = [{"name": APPROVAL_CHECK_EMOJI, "users": ["U0COLLEAGUE"]}]

        self.reactor.sync_approval_check(CHANNEL, TS, [True], linked=1, message=scanned, target=URL)

        assert self.wire.calls == []

    def test_the_scan_then_the_recheck_place_one_check(self) -> None:
        scanned = copy.deepcopy(self.wire.message)

        for _pass in ("scan", "recheck"):
            self.reactor.sync_approval_check(CHANNEL, TS, [True], linked=1, message=scanned, target=URL)

        assert self.wire.calls == [("reactions.add", "U0FACTORYBOT")]

    def test_the_bots_check_already_there_means_no_second_one(self) -> None:
        self.wire.message["reactions"] = [{"name": APPROVAL_CHECK_EMOJI, "users": ["U0FACTORYBOT"]}]

        self.sync(approved=True)

        assert self.wire.calls == []

    def test_the_check_receipt_names_the_announcement_and_its_message(self) -> None:
        self.wire.message["text"] = "Release 4.2 is out: the new order list pages and the search fixes"

        self.sync(approved=True)

        post = self.receipt.call_args.kwargs["post"]
        assert post.summary == f":{APPROVAL_CHECK_EMOJI}: broadcast outcome: Release 4.2 is out: the new order list…"
        assert post.message.mrkdwn == f"<https://slack.com/archives/{CHANNEL}/p1794598000000100|message>"

    def test_the_check_receipt_quotes_the_announcement_without_pinging_anyone(self) -> None:
        self.wire.message["text"] = "<!here> <@U0LEAD> shipped <https://wiki.example/r|the release notes>"

        self.sync(approved=True)

        summary = self.receipt.call_args.kwargs["post"].summary
        assert summary == f":{APPROVAL_CHECK_EMOJI}: broadcast outcome: here @U0LEAD shipped the release notes"
        assert "<" not in summary


class TestTheApprovalCheckUnderAnApprovalHold(TestCase):
    def setUp(self) -> None:
        seed_default_presets_and_schedules()
        seed_forbidding_posture()
        allow_slack_channels(CHANNEL)
        self.enterContext(patch("teatree.core.on_behalf_egress.notify_user_on_behalf_post"))
        ScannedBroadcast.objects.create(channel=CHANNEL, slack_ts=TS, mr_urls=[URL])
        forge_shows(URL, approved=True, reviewed_by_factory=True)
        self.wire = FakeSlackWire(TS, message={"user": "U0COLLEAGUE"})
        self.enterContext(patch.object(slack_http.httpx, "post", self.wire))
        self.enterContext(patch.object(slack_http.httpx, "get", self.wire))
        self.reactor = OutcomeReactor(
            SlackBotBackend(bot_token="xoxb-bot", user_token="xoxp-user", user_id="U0ADMIN", dm_channel_id="D0SELF")
        )
        OnBehalfApproval.record(URL, f"{OUTCOME_REACTION_PREFIX}{APPROVAL_CHECK_EMOJI}", "U0ADMIN")

    def scan(self, message: RawAPIDict) -> None:
        self.reactor.sync_approval_check(CHANNEL, TS, [True], linked=1, message=copy.deepcopy(message), target=URL)

    def approval_spent(self) -> bool:
        return OnBehalfApproval.objects.get().consumed_at is not None

    def test_a_colleagues_check_costs_nothing_on_any_scan(self) -> None:
        self.wire.message["reactions"] = [{"name": APPROVAL_CHECK_EMOJI, "users": ["U0COLLEAGUE"]}]

        for _tick in range(2):
            self.scan(self.wire.message)

        assert (self.wire.calls, self.wire.reads) == ([], 0)
        assert not self.approval_spent()
        assert not OnBehalfAudit.objects.exists()

    def test_a_colleagues_check_found_by_the_wire_spends_no_approval_and_audits_nothing(self) -> None:
        scanned = copy.deepcopy(self.wire.message)
        self.wire.message["reactions"] = [{"name": APPROVAL_CHECK_EMOJI, "users": ["U0COLLEAGUE"]}]

        self.scan(scanned)
        self.scan(self.wire.message)

        assert (self.wire.calls, self.wire.reads) == ([], 1)
        assert not self.approval_spent()
        assert not OnBehalfAudit.objects.exists()

    def test_the_factory_places_its_check_once_and_a_later_scan_repeats_nothing(self) -> None:
        scanned = copy.deepcopy(self.wire.message)

        for _tick in range(2):
            self.scan(scanned)

        assert self.wire.calls == [("reactions.add", "U0FACTORYBOT")]
        assert self.wire.reads == 1
        assert self.approval_spent()
        assert OnBehalfAudit.objects.count() == 1
