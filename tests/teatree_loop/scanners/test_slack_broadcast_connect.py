"""The one decision on the green check, the account it goes out under, and the messages it may go on.

The identity, refusal and burst cases run the real egress, gate and Slack backend; only Slack's HTTP answers are faked.
"""

from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.backends.slack import http as slack_http
from teatree.backends.slack.bot import SlackBotBackend
from teatree.core.colleague_actions import COLLEAGUE_PR_REVIEW, OUTCOME_REACTION_PREFIX
from teatree.core.models import ModeOverride, OutboundClaim, ReviewRequestPost, ScannedBroadcast, SendAudit
from teatree.loop.review_request_tracker import record_review_request_post
from teatree.loop.scanners.slack_broadcast_connect import (
    CheckChange,
    OutcomeReactor,
    approval_check_change,
    approval_check_settled,
)
from teatree.loops.preset_seed import seed_default_presets_and_schedules
from teatree.types import APPROVAL_CHECK_EMOJI
from tests._forge_heads import forge_shows
from tests._send_gate import allow_slack_channels
from tests._slack_reaction_wire import FakeSlackWire
from tests.teatree_core._on_behalf_gate_helpers import seed_away_posture, seed_forbidding_posture


@pytest.mark.parametrize(
    ("approvals", "linked", "change"),
    [
        ((True, True, True), 3, CheckChange.ADD),
        ((False, False, True), 3, CheckChange.REMOVE),
        ((True, True), 3, CheckChange.LEAVE),
        ((True, None), 2, CheckChange.LEAVE),
        ((False, None), 2, CheckChange.REMOVE),
        ((), 0, CheckChange.LEAVE),
    ],
)
def test_the_check_is_due_only_when_every_linked_mr_was_read_approved(
    approvals: tuple[bool | None, ...], linked: int, change: CheckChange
) -> None:
    assert approval_check_change(approvals, linked=linked) is change


CHANNEL = "C0REVIEWS01"
TS = "1794598000.000100"
URL = "https://gitlab.example.com/team/project/-/merge_requests/59"
BOT, OWNER = "U0FACTORYBOT", "U0ADMIN"
CHECK_ACTION = f"{OUTCOME_REACTION_PREFIX}{APPROVAL_CHECK_EMOJI}"


def _backend(*, owner_dm_only: bool = False, owners_token: bool = True) -> SlackBotBackend:
    return SlackBotBackend(
        bot_token="xoxb-bot",
        user_token="xoxp-user" if owners_token else "",
        user_id=OWNER,
        dm_channel_id="D0SELF",
        owner_dm_only=owner_dm_only,
    )


class _OnARequestMessage(TestCase):
    def setUp(self) -> None:
        seed_default_presets_and_schedules()
        ModeOverride.objects.set_override("present", reason="the preset this test exercises")
        allow_slack_channels(CHANNEL)
        self.enterContext(patch("teatree.core.on_behalf_egress.notify_user_on_behalf_post"))
        ScannedBroadcast.objects.create(channel=CHANNEL, slack_ts=TS, mr_urls=[URL])
        self.wire = FakeSlackWire(TS, message={"user": "U0COLLEAGUE"})
        self.enterContext(patch.object(slack_http.httpx, "post", self.wire))
        self.enterContext(patch.object(slack_http.httpx, "get", self.wire))

    def sync(self, backend: SlackBotBackend, *, approved: bool) -> None:
        OutcomeReactor(backend).sync_approval_check(
            CHANNEL, TS, [approved], linked=1, message=self.wire.scanned(), target=URL
        )

    @staticmethod
    def audited() -> list[str]:
        return list(SendAudit.objects.filter(action=CHECK_ACTION).values_list("allowlist_verdict", flat=True))


class TestTheCheckOnARequestThisInstanceReviewed(_OnARequestMessage):
    def setUp(self) -> None:
        super().setUp()
        forge_shows(URL, approved=True, reviewed_by_factory=True)

    def test_a_bot_in_the_channel_places_it_and_takes_it_back_as_itself(self) -> None:
        self.sync(_backend(), approved=True)
        forge_shows(URL, approved=False)
        self.sync(_backend(), approved=False)

        assert self.wire.calls == [("reactions.add", BOT), ("reactions.remove", BOT)]

    def test_a_bot_that_speaks_only_to_its_owner_places_it_and_takes_it_back_as_the_owner(self) -> None:
        self.sync(_backend(owner_dm_only=True), approved=True)
        forge_shows(URL, approved=False)
        self.sync(_backend(owner_dm_only=True), approved=False)

        assert self.wire.calls == [("reactions.add", OWNER), ("reactions.remove", OWNER)]
        assert self.audited() == ["allowed"]

    def test_a_check_the_owner_put_there_himself_is_never_taken_back(self) -> None:
        self.wire.message["reactions"] = [{"name": APPROVAL_CHECK_EMOJI, "users": [OWNER]}]
        self.sync(_backend(owner_dm_only=True), approved=True)
        forge_shows(URL, approved=False)

        self.sync(_backend(owner_dm_only=True), approved=False)

        assert self.wire.calls == []
        assert self.wire.reactors(APPROVAL_CHECK_EMOJI) == [OWNER]

    def test_slack_refusing_it_for_good_is_recorded_as_refused_and_never_sent_again(self) -> None:
        self.wire.refuse_add = "not_in_channel"

        for _pass in range(3):
            self.sync(_backend(), approved=True)

        assert self.wire.calls == [("reactions.add", BOT)]
        assert self.audited() == ["refused"]

    def test_a_dm_only_bot_without_the_owners_token_is_refused_once_and_sends_nothing(self) -> None:
        for _pass in range(3):
            self.sync(_backend(owner_dm_only=True, owners_token=False), approved=True)

        assert self.wire.calls == []
        assert self.audited() == ["refused"]

    def test_a_refusal_that_may_pass_later_is_tried_again(self) -> None:
        self.wire.refuse_add = "fatal_error"

        self.sync(_backend(), approved=True)
        self.wire.refuse_add = ""
        self.sync(_backend(), approved=True)

        assert self.wire.calls == [("reactions.add", BOT), ("reactions.add", BOT)]
        assert self.wire.reactors(APPROVAL_CHECK_EMOJI) == [BOT]


class TestTheCheckOnAMessageThisInstanceNeverHandled(_OnARequestMessage):
    """A new database reads the channel's recent history; an approved request there is not ticked in a burst."""

    def setUp(self) -> None:
        super().setUp()
        forge_shows(URL, approved=True)

    def test_a_colleagues_request_it_did_not_review_gets_no_check(self) -> None:
        self.sync(_backend(), approved=True)

        assert self.wire.calls == []
        assert self.audited() == []

    def test_an_own_request_found_in_the_channel_rather_than_posted_here_gets_no_check(self) -> None:
        self.wire.message["user"] = OWNER
        record_review_request_post(mr_url=URL, slack_channel_id=CHANNEL, slack_thread_ts=TS, overlay="")

        self.sync(_backend(), approved=True)

        assert self.wire.calls == []
        assert ReviewRequestPost.objects.on_message(CHANNEL, TS).exists()


class TestTheCheckAPresetHolds(_OnARequestMessage):
    """On our own request message the check is a ``merge_reaction``; this preset allows the colleague review only."""

    def setUp(self) -> None:
        super().setUp()
        forge_shows(URL, approved=True, reviewed_by_factory=True)
        record_review_request_post(mr_url=URL, slack_channel_id=CHANNEL, slack_thread_ts=TS, overlay="")
        seed_away_posture(COLLEAGUE_PR_REVIEW)

    @staticmethod
    def refusals() -> list[str]:
        held = OutboundClaim.objects.filter(kind=OutboundClaim.Kind.SLACK_REACTION, drift_detected=True)
        return list(held.values_list("drift_reason", flat=True))

    def test_three_passes_make_no_slack_call_and_leave_one_recorded_refusal(self) -> None:
        for _pass in range(3):
            self.sync(_backend(), approved=True)

        assert self.wire.calls == []
        assert len(self.audited()) == 1
        [refusal] = self.refusals()
        assert "'afk'" in refusal
        assert not approval_check_settled(CHANNEL, TS, self.wire.scanned())

    def test_the_check_goes_out_once_the_preset_lets_it(self) -> None:
        self.sync(_backend(), approved=True)
        ModeOverride.objects.set_override("present", reason="the owner is back")

        self.sync(_backend(), approved=True)

        assert self.wire.calls == [("reactions.add", BOT)]
        assert self.refusals() == []


class TestTakingBackATickPlacedAsTheOwner(_OnARequestMessage):
    def test_waits_for_the_gate_while_the_posture_holds_his_voice(self) -> None:
        seed_forbidding_posture()
        forge_shows(URL, approved=False, reviewed_by_factory=True)
        self.wire.message["reactions"] = [{"name": APPROVAL_CHECK_EMOJI, "users": [OWNER]}]
        OutboundClaim.objects.record_reaction(channel=CHANNEL, ts=TS, emoji=APPROVAL_CHECK_EMOJI)

        self.sync(_backend(owner_dm_only=True), approved=False)

        assert self.wire.calls == []
        assert self.wire.reactors(APPROVAL_CHECK_EMOJI) == [OWNER]
