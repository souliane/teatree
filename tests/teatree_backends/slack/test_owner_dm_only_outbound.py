"""A dm_only Slack backend writes only into its owner's DM under the bot token, and reads only named lookups.

The person's own token never joins, invites into or creates a channel; its posts go on to the on-behalf gate, which
keeps a held post under the bot's identity. A full-profile backend is unrestricted, as before.
"""

from collections.abc import Callable
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.backends.slack.bot import SlackBotBackend
from teatree.backends.slack.routing import (
    CHANNEL_REACH_METHODS,
    DM_OPEN_METHOD,
    DM_WRITE_METHODS,
    READ_METHODS,
    OwnerDmOnlyError,
)
from teatree.core.colleague_actions import REVIEW_REQUEST_RESUME_POST
from teatree.core.models import ConfigSetting, OnBehalfApproval
from teatree.core.on_behalf_egress import OnBehalfSlackEgress
from teatree.deployment_mode import MODE_SETTING
from teatree.on_behalf_gate import OnBehalfContext
from teatree.personal_actions import PERSONAL_ACTIONS_SETTING
from tests._control_store import ControlStore
from tests.teatree_core._on_behalf_gate_helpers import seed_away_posture, seed_forbidding_posture
from tests.teatree_core.test_on_behalf_egress import _APPROVER, _TARGET, _seed_slack_identity

OWNER, OWNER_DM = "UOWNERSELF", "DOWNERSELF"
COLLEAGUE, COLLEAGUE_DM, CHANNEL = "UCOLLEAGUE", "DCOLLEAGUE", "CTEAMROOM"
BOT, PERSON = "xoxb-test", "xoxp-test"
DM_ONLY, FULL = "dm_only", "full"
ELSEWHERE = ((COLLEAGUE_DM, "colleague-dm"), (COLLEAGUE, "colleague-id"), (CHANNEL, "channel"), ("", "nowhere"))
NEVER_FOR_THE_BOT = (
    "conversations.join",
    "conversations.invite",
    "conversations.create",
    "conversations.leave",
    "chat.scheduleMessage",
    "files.upload",
    "pins.add",
)


def _backend(profile: str = DM_ONLY) -> SlackBotBackend:
    return SlackBotBackend(
        bot_token=BOT, user_token=PERSON, user_id=OWNER, dm_channel_id=OWNER_DM, owner_dm_only=profile == DM_ONLY
    )


def _payload(method: str, destination: str) -> dict[str, object]:
    if method == DM_OPEN_METHOD:
        return {"users": destination}
    return {"channel": destination, "ts": "1.0", "name": "eyes", "text": "hello"}


@pytest.mark.parametrize(
    ("method", "destination", "token", "profile", "sent"),
    [
        *(pytest.param(m, OWNER_DM, BOT, DM_ONLY, True, id=f"bot-{m}-owner-dm") for m in sorted(DM_WRITE_METHODS)),
        pytest.param("chat.postMessage", OWNER, BOT, DM_ONLY, True, id="bot-post-owner-id"),
        *(
            pytest.param(m, where, BOT, DM_ONLY, False, id=f"bot-{m}-{label}")
            for m in sorted(DM_WRITE_METHODS)
            for where, label in ELSEWHERE
        ),
        pytest.param(DM_OPEN_METHOD, OWNER, BOT, DM_ONLY, True, id="bot-open-owner"),
        pytest.param(DM_OPEN_METHOD, COLLEAGUE, BOT, DM_ONLY, False, id="bot-open-colleague"),
        pytest.param(DM_OPEN_METHOD, f"{OWNER},{COLLEAGUE}", BOT, DM_ONLY, False, id="bot-open-group"),
        *(pytest.param(m, OWNER_DM, BOT, DM_ONLY, False, id=f"bot-{m}") for m in NEVER_FOR_THE_BOT),
        *(
            pytest.param(m, where, PERSON, DM_ONLY, m not in CHANNEL_REACH_METHODS, id=f"person-{m}-{label}")
            for m in (*sorted(DM_WRITE_METHODS), DM_OPEN_METHOD, *NEVER_FOR_THE_BOT)
            for where, label in ((OWNER_DM, "owner-dm"), (CHANNEL, "channel"))
        ),
        pytest.param("chat.postMessage", CHANNEL, PERSON, FULL, True, id="full-person-post-channel"),
        pytest.param("conversations.join", CHANNEL, BOT, FULL, True, id="full-bot-join"),
        pytest.param(DM_OPEN_METHOD, COLLEAGUE, BOT, FULL, True, id="full-bot-open-colleague"),
    ],
)
def test_a_dm_only_backend_writes_only_into_its_owner_dm_and_never_reaches_a_channel_with_the_person_token(
    method: str, destination: str, token: str, profile: str, *, sent: bool
) -> None:
    backend = _backend(profile)

    with patch.object(backend._http, "post", return_value={"ok": True}) as transport:
        if sent:
            backend._post(method, _payload(method, destination), token=token)
        else:
            with pytest.raises(OwnerDmOnlyError, match=method):
                backend._post(method, _payload(method, destination), token=token)

    assert [call.kwargs["token"] for call in transport.call_args_list] == ([token] if sent else [])


@pytest.mark.parametrize(
    ("method", "token", "profile", "read"),
    [
        *(pytest.param(m, BOT, DM_ONLY, True, id=f"bot-{m}") for m in sorted(READ_METHODS)),
        pytest.param("conversations.history", PERSON, DM_ONLY, True, id="person-history"),
        pytest.param("users.info", PERSON, DM_ONLY, True, id="person-users-info"),
        pytest.param("chat.postMessage", BOT, DM_ONLY, False, id="bot-post-spelled-as-get"),
        pytest.param("chat.postMessage", PERSON, DM_ONLY, False, id="person-post-spelled-as-get"),
        pytest.param("conversations.join", PERSON, DM_ONLY, False, id="person-join-spelled-as-get"),
        pytest.param("users.profile.set", BOT, DM_ONLY, False, id="bot-profile-set"),
        pytest.param("chat.postMessage", BOT, FULL, True, id="full-bot-anything"),
        pytest.param("users.profile.set", PERSON, FULL, True, id="full-person-anything"),
    ],
)
def test_a_dm_only_backend_reads_only_named_lookups_under_either_token(
    method: str, token: str, profile: str, *, read: bool
) -> None:
    backend = _backend(profile)

    with patch.object(backend._http, "get", return_value={"ok": True}) as transport:
        if read:
            backend.get(method, {}, token=token)
        else:
            with pytest.raises(OwnerDmOnlyError, match=method):
                backend.get(method, {}, token=token)

    assert transport.call_count == int(read)


type Send = Callable[[SlackBotBackend, str], object]

SENDS: dict[str, Send] = {
    "post": lambda bot, where: bot.post_message(channel=where, text="hello"),
    "reply": lambda bot, where: bot.post_reply(channel=where, ts="1.0", text="hello"),
    "update": lambda bot, where: bot.update_message(
        channel=where, ts="1.0", text="hello", blocks=[{"type": "section", "text": {"type": "mrkdwn", "text": "hi"}}]
    ),
    "react": lambda bot, where: bot.react(channel=where, ts="1.0", emoji="eyes"),
    "post-routed": lambda bot, where: bot.post_routed(channel=where, text="hello"),
    "post-routed-as-bot": lambda bot, where: bot.post_routed(channel=where, text="hello", as_bot=True),
    "react-routed": lambda bot, where: bot.react_routed(channel=where, ts="1.0", emoji="eyes"),
    "edit-own": lambda bot, where: bot.change_own_routed(channel=where, ts="1.0", text="hello"),
    "delete-own": lambda bot, where: bot.change_own_routed(channel=where, ts="1.0", text=None),
    "unreact-own": lambda bot, where: bot.remove_own_reaction_routed(channel=where, ts="1.0", emoji="eyes"),
    "join": lambda bot, where: bot.join_conversation(where),
    "open": lambda bot, where: bot.open_dm(where),
}


#: The routed sends that leave under the person's own token, so the on-behalf gate in front of them decides.
IN_THE_PERSONS_NAME = frozenset({"post-routed", "react-routed", "unreact-own"})


@pytest.mark.parametrize("send", sorted(set(SENDS) - IN_THE_PERSONS_NAME))
@pytest.mark.parametrize("destination", [COLLEAGUE_DM, COLLEAGUE, CHANNEL])
def test_every_bot_send_of_a_dm_only_backend_refuses_any_place_but_the_owner_dm(send: str, destination: str) -> None:
    backend = _backend()

    with (
        patch.object(backend._http, "post") as post,
        patch.object(backend._http, "get") as get,
        pytest.raises(OwnerDmOnlyError),
    ):
        SENDS[send](backend, destination)

    assert (post.call_count, get.call_count) == (0, 0)


class TestARoutedSendElsewhereLeavesUnderThePersonsOwnToken(TestCase):
    def test_a_routed_post_or_reaction_to_a_colleague_goes_out_as_the_person(self) -> None:
        for send in sorted(IN_THE_PERSONS_NAME):
            for destination in (COLLEAGUE_DM, CHANNEL):
                backend = _backend()
                with (
                    self.subTest(send=send, destination=destination),
                    patch.object(backend._http, "post", return_value={"ok": True, "ts": "2.0"}) as transport,
                    patch.object(backend._http, "get", return_value={"ok": True, "message": {}}),
                ):
                    SENDS[send](backend, destination)

                    assert [call.kwargs["token"] for call in transport.call_args_list] == [PERSON]


@pytest.mark.parametrize("send", ["post", "post-routed", "post-routed-as-bot", "delete-own"])
@pytest.mark.parametrize("destination", [OWNER_DM, OWNER])
def test_a_dm_only_backend_speaks_in_its_owner_dm_under_the_bot_token(send: str, destination: str) -> None:
    backend = _backend()

    with patch.object(backend._http, "post", return_value={"ok": True, "ts": "2.0"}) as transport:
        SENDS[send](backend, destination)

    assert [call.kwargs["token"] for call in transport.call_args_list] == [BOT]


OPERATOR, OPERATOR_DM = "UOPERATORONE", "DOPERATORONE"
REACH_AN_OPERATOR: dict[str, Send] = {
    "open-dm": lambda bot, _where: bot.open_dm(OPERATOR),
    "post-by-id": lambda bot, _where: bot.post_message(channel=OPERATOR, text="question"),
    "reply-in-dm": lambda bot, _where: bot.post_reply(channel=OPERATOR_DM, ts="1.0", text="reply"),
    "routed-as-bot": lambda bot, _where: bot.post_routed(channel=OPERATOR, text="follow-up", as_bot=True),
}


@pytest.mark.parametrize("reach", sorted(REACH_AN_OPERATOR))
def test_a_bot_pinned_to_its_owner_reaches_no_registered_operator(reach: str) -> None:
    bot = SlackBotBackend(bot_token=BOT, user_token=PERSON, user_id=OWNER, dm_channel_id=OWNER_DM, pinned_to_owner=True)
    bot.allow_operator_dms(lambda: frozenset({OPERATOR}))

    with (
        patch.object(bot._http, "post") as post,
        patch.object(bot._http, "get") as lookup,
        pytest.raises(OwnerDmOnlyError),
    ):
        REACH_AN_OPERATOR[reach](bot, "")

    assert (bot.owner_dm_only, post.call_count, lookup.call_count) == (True, 0, 0)


class TestTheOnBehalfEgressCannotWriteWithThePersonTokenOfADmOnlyBackend(TestCase):
    """The approved path that fires for a fake backend (``TestColleagueGate``) reaches no wire for a dm_only one."""

    @pytest.fixture(autouse=True)
    def _ctx(self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch) -> None:
        _seed_slack_identity(control_store)
        seed_forbidding_posture()
        ConfigSetting.objects.set_value("send_proxy_allowlist", [f"slack:{CHANNEL}", f"slack:{COLLEAGUE_DM}"])
        monkeypatch.setattr("teatree.core.notify.messaging_from_overlay", lambda _o=None: None)

    def test_an_approved_colleague_post_or_reaction_reaches_no_wire(self) -> None:
        sends: dict[str, Callable[[OnBehalfSlackEgress, str], object]] = {
            "review_nag_post": lambda egress, where: egress.post(
                channel=where,
                text="day-1 nag",
                target=_TARGET,
                action="review_nag_post",
                context=OnBehalfContext(own_mr=True, target=_TARGET),
            ),
            "merge_reaction": lambda egress, where: egress.react(
                channel=where, ts="1.1", emoji="merge", target=_TARGET, action="merge_reaction"
            ),
        }
        for destination in (CHANNEL, COLLEAGUE_DM):
            for action, send in sends.items():
                OnBehalfApproval.record(target=_TARGET, action=action, approver_id=_APPROVER)
                backend = _backend()
                with (
                    self.subTest(destination=destination, action=action),
                    patch.object(backend._http, "post") as transport,
                ):
                    with pytest.raises(OwnerDmOnlyError):
                        send(OnBehalfSlackEgress(backend), destination)
                    transport.assert_not_called()

    def test_an_approved_reaction_refused_once_is_refused_again_on_the_same_message(self) -> None:
        backend = _backend()
        with patch.object(backend._http, "post") as transport:
            for _attempt in range(2):
                OnBehalfApproval.record(target=_TARGET, action="merge_reaction", approver_id=_APPROVER)
                with pytest.raises(OwnerDmOnlyError):
                    OnBehalfSlackEgress(backend).react(
                        channel=CHANNEL, ts="1.1", emoji="merge", target=_TARGET, action="merge_reaction"
                    )
        transport.assert_not_called()


class TestAPersonalInstanceAsksForReviewInTheOwnersName(TestCase):
    """The one colleague post a personal instance makes in the person's name: the review request and its resume."""

    @pytest.fixture(autouse=True)
    def _ctx(self, control_store: ControlStore, monkeypatch: pytest.MonkeyPatch) -> None:
        _seed_slack_identity(control_store)
        ConfigSetting.objects.set_value("send_proxy_allowlist", [f"slack:{CHANNEL}"])
        monkeypatch.setattr("teatree.core.notify.messaging_from_overlay", lambda _o=None: None)
        monkeypatch.setenv(PERSONAL_ACTIONS_SETTING, REVIEW_REQUEST_RESUME_POST)
        seed_away_posture(REVIEW_REQUEST_RESUME_POST)
        self.monkeypatch = monkeypatch
        self.backend = _backend()
        self.post = self.enterContext(patch.object(self.backend._http, "post", return_value={"ok": True, "ts": "1.0"}))
        self.get = self.enterContext(
            patch.object(self.backend._http, "get", return_value={"ok": True, "messages": [{"ts": "1.0"}]})
        )

    def _resume(self) -> None:
        OnBehalfSlackEgress(self.backend).post(
            channel=CHANNEL,
            text="a line",
            target=_TARGET,
            action=REVIEW_REQUEST_RESUME_POST,
            context=OnBehalfContext(own_mr=True, target=_TARGET),
            receipt=False,
        )

    def test_a_personal_instance_sends_it_in_his_name_under_a_preset_that_allows_just_that(self) -> None:
        self.monkeypatch.setenv(MODE_SETTING, "personal")

        self._resume()

        assert [(c.args[0], c.kwargs["token"]) for c in self.post.call_args_list] == [("chat.postMessage", PERSON)]

    def test_a_company_instance_keeps_it_under_the_bot_which_reaches_only_the_owner_dm(self) -> None:
        with pytest.raises(OwnerDmOnlyError):
            self._resume()

        self.post.assert_not_called()

    def test_a_colleague_channel_is_read_as_him_and_stays_closed_to_an_ungated_post(self) -> None:
        self.backend.fetch_thread_replies(channel=CHANNEL, thread_ts="1.0")
        self.backend.fetch_message(channel=CHANNEL, ts="1.0")

        assert {c.kwargs["token"] for c in self.get.call_args_list} == {PERSON}
        with pytest.raises(OwnerDmOnlyError):
            self.backend.post_message(channel=CHANNEL, text="a line")
        self.post.assert_not_called()
