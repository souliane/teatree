import json
import os
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.backends.slack.bot import SlackBotBackend
from teatree.backends.slack.listener_heartbeat import FILENAME
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import PendingChatInjection, ThreadBinding, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.loops import slack_catchup_job, slack_inbound
from teatree.ops.models import Operator
from teatree.ops.models.operator import OperatorRole
from teatree.slack_catchup.window import CatchUpRefusedError
from teatree.types import RawAPIDict
from tests._admin_channel_kit import ADMIN_CHANNEL
from tests._control_store import bound_control_store

_BOT_TOKEN = "xoxb-demo"
_OWNER = "U0DEMOOWNER"
_BACKEND_OWNER = "U0BACKENDID"
_CHANNEL = "D0DEMOOWNER"
_SECOND_ADMIN = "U0SECONDADMIN"
_COLLEAGUE = "U0COLLEAGUE"
_CARD = QuestionCard(
    decision=AdminDecision.ARCHITECTURE,
    checked=("No standing answer covers it.",),
    blocker="Only the admin can choose.",
    why="The answer changes what the factory does next.",
    options=(CardOption("Yes", "I go ahead.", recommended=True), CardOption("No", "I leave it as it is.")),
    about=CardSubject.factory("The widget rollout plan"),
)


class TestSlackCatchUpOwner(TestCase):
    def setUp(self) -> None:
        self.directory = Path(self.enterContext(TemporaryDirectory()))
        self.control_store = bound_control_store(self)
        self.control_store.set_settings({"overlays": {"t3-teatree": {"slack_user_id": _OWNER}}})
        self.enterContext(patch.dict(os.environ, {"T3_OVERLAY_NAME": "t3-teatree"}))
        self.enterContext(patch("teatree.paths.DATA_DIR", self.directory))
        self.enterContext(patch("teatree.backends.slack.listener_heartbeat.DATA_DIR", self.directory))
        listener_died = time.time() - 600
        (self.directory / FILENAME).write_text(
            json.dumps(
                {"updated_at": listener_died, "interval_seconds": 15, "overlays": {"t3-teatree": listener_died}}
            ),
            encoding="utf-8",
        )
        self.enterContext(
            patch(
                "teatree.backends.slack.http.SlackHttpClient.post_with_header",
                return_value=({"ok": True, "user_id": "U0DEMOBOT", "bot_id": "B0DEMOBOT"}, ""),
            )
        )
        self.backend = SlackBotBackend(bot_token=_BOT_TOKEN, user_id="")
        self.enterContext(patch.object(self.backend, "get", side_effect=self.get))
        self.enterContext(patch.object(self.backend, "_post", side_effect=self.post))
        for module in (slack_catchup_job, slack_inbound):
            self.enterContext(patch.object(module, "messaging_from_overlay", return_value=self.backend))
        self.wake = self.enterContext(patch.object(slack_inbound, "wake_slack_answer")).enqueue
        slack_inbound.reset_dm_recorders()
        self.addCleanup(slack_inbound.reset_dm_recorders)
        self.opened_for: list[str] = []
        self.timestamp = f"{time.time() - 30:.6f}"
        self.read: list[tuple[str, str]] = []
        self.ims: list[RawAPIDict] = []
        self.history: dict[str, list[RawAPIDict]] = {}
        self.replies: dict[str, list[RawAPIDict]] = {}

    def get(self, method: str, params: dict[str, str | int], **_kwargs: object) -> RawAPIDict:
        channel = str(params.get("channel", ""))
        self.read.append((method, channel))
        if method == "conversations.list":
            return {"ok": True, "channels": self.ims}
        if method == "conversations.history":
            return {"ok": True, "messages": self.history.get(channel, self._owner_dm() if channel == _CHANNEL else [])}
        if method == "conversations.replies":
            return {"ok": True, "messages": self.replies.get(str(params["ts"]), [])}
        if method == "bots.info":
            return {"ok": True, "bot": {"id": "B0DEMOBOT", "app_id": "A0DEMOBOT"}}
        message = f"Unexpected Slack read: {method}"
        raise AssertionError(message)

    def _owner_dm(self) -> list[RawAPIDict]:
        return [
            {"ts": self.timestamp, "user": self.backend.user_id or _OWNER, "text": "owner reply"},
            {"ts": f"{float(self.timestamp) + 1:.6f}", "user": "U0DEMOBOT", "text": "bot reply"},
        ]

    def post(self, method: str, payload: dict[str, object], **_kwargs: object) -> RawAPIDict:
        assert method == "conversations.open"
        self.opened_for.append(str(payload["users"]))
        return {"ok": True, "channel": {"id": _CHANNEL}}

    def assert_owner_reply_recorded(self, owner: str = _OWNER) -> None:
        assert set(self.opened_for) == {owner}
        assert list(PendingChatInjection.objects.values_list("slack_ts", "channel", "text", "overlay")) == [
            (self.timestamp, _CHANNEL, "owner reply", "t3-teatree")
        ]
        self.wake.assert_called_once()

    def test_inbox_job_recovers_the_owners_dm(self) -> None:
        assert slack_inbound.slack_catch_up_job("t3-teatree").scan() == []

        self.assert_owner_reply_recorded()
        assert slack_catchup_job.CatchUpState.load("t3-teatree").caught_up_at is not None
        assert self.backend.user_id == ""

    def test_listener_reconnect_recovers_the_owners_dm(self) -> None:
        slack_inbound.catch_up_on_connect("t3-teatree", time.time() - 600)

        self.assert_owner_reply_recorded()
        assert slack_catchup_job.CatchUpState.load_memo("t3-teatree")

    def test_missing_owner_still_refuses_and_keeps_the_cursor_unset(self) -> None:
        self.control_store.set_setting("overlays", {"t3-teatree": {"slack_user_id": ""}})

        with pytest.raises(CatchUpRefusedError, match="no bot DM channel resolves for the owner"):
            slack_inbound.slack_catch_up_job("t3-teatree").scan()

        assert self.opened_for == []
        assert not PendingChatInjection.objects.exists()
        assert slack_catchup_job.CatchUpState.load("t3-teatree").caught_up_at is None

    def test_backend_owner_takes_precedence_over_the_overlay_owner(self) -> None:
        self.backend = SlackBotBackend(bot_token=_BOT_TOKEN, user_id=_BACKEND_OWNER)
        self.enterContext(patch.object(self.backend, "get", side_effect=self.get))
        self.enterContext(patch.object(self.backend, "_post", side_effect=self.post))
        for module in (slack_catchup_job, slack_inbound):
            self.enterContext(patch.object(module, "messaging_from_overlay", return_value=self.backend))

        slack_inbound.slack_catch_up_job("t3-teatree").scan()

        self.assert_owner_reply_recorded(_BACKEND_OWNER)

    def test_every_admins_dm_sent_while_the_listener_was_down_is_recorded_and_a_colleagues_is_not_read(self) -> None:
        Operator.objects.create(gitlab_handle="second.admin", role=OperatorRole.ADMIN, slack_id=_SECOND_ADMIN)
        Operator.objects.create(gitlab_handle="colleague", role=OperatorRole.COLLABORATOR, slack_id=_COLLEAGUE)
        self.ims = [
            {"id": _CHANNEL, "user": _OWNER},
            {"id": "D0SECONDADMIN", "user": _SECOND_ADMIN},
            {"id": "D0COLLEAGUE", "user": _COLLEAGUE},
        ]
        second = f"{time.time() - 40:.6f}"
        self.history["D0SECONDADMIN"] = [{"ts": second, "user": _SECOND_ADMIN, "text": "second admin reply"}]

        slack_inbound.slack_catch_up_job("t3-teatree").scan()

        assert set(PendingChatInjection.objects.values_list("channel", "text")) == {
            (_CHANNEL, "owner reply"),
            ("D0SECONDADMIN", "second admin reply"),
        }
        assert ("conversations.history", "D0COLLEAGUE") not in self.read

    def test_untagged_admin_replies_in_followed_threads_sent_while_the_listener_was_down_are_recorded(self) -> None:
        card_root, bound_root = (f"{time.time() - days * 86400:.6f}" for days in (3, 2))
        DeferredQuestion.record("Can I ship?", card=_CARD, slack_ts=card_root, slack_channel=ADMIN_CHANNEL)
        bound = Ticket.objects.create(overlay="t3-teatree", issue_url="https://gitlab.com/acme/w/-/issues/7")
        ThreadBinding.bind(ticket=bound, channel="C0TEAM", thread_ts=bound_root)
        foreign_root, foreign_reply, card_reply, bound_reply = (f"{time.time() - ago:.6f}" for ago in (120, 60, 50, 45))
        self.history[ADMIN_CHANNEL] = [
            {
                "ts": foreign_root,
                "thread_ts": foreign_root,
                "user": _OWNER,
                "text": "a chat",
                "latest_reply": foreign_reply,
            },
            {"ts": f"{time.time() - 90:.6f}", "user": _OWNER, "text": "a top-level note"},
        ]
        self.replies[card_root] = [
            {"ts": card_root, "user": "U0DEMOBOT", "text": "Can I ship?"},
            {"ts": card_reply, "thread_ts": card_root, "user": _OWNER, "text": "yes, but only the test record"},
            {"ts": f"{time.time() - 20:.6f}", "thread_ts": card_root, "user": "U0DEMOBOT", "text": "noted"},
        ]
        self.replies[bound_root] = [
            {"ts": bound_root, "user": _OWNER, "text": "<@U0DEMOBOT> look at this"},
            {"ts": bound_reply, "thread_ts": bound_root, "user": _OWNER, "text": "and the second part?"},
        ]
        self.replies[foreign_root] = [
            {"ts": foreign_root, "thread_ts": foreign_root, "user": _OWNER, "text": "a chat"},
            {"ts": foreign_reply, "thread_ts": foreign_root, "user": _OWNER, "text": "between two admins"},
        ]

        slack_inbound.slack_catch_up_job("t3-teatree").scan()

        assert set(
            PendingChatInjection.objects.exclude(channel=_CHANNEL).values_list("channel", "thread_ts", "text")
        ) == {
            (ADMIN_CHANNEL, card_root, "yes, but only the test record"),
            ("C0TEAM", bound_root, "and the second part?"),
        }
