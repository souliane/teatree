from collections.abc import Iterator
from typing import Any
from unittest.mock import patch

import httpx
import pytest
from asgiref.sync import async_to_sync
from django.contrib.auth import get_user_model
from django.core.management import call_command

from teatree.backends.slack import http as slack_http
from teatree.backends.slack.bot import SlackBotBackend
from teatree.backends.slack.http import SlackHttpClient
from teatree.backends.slack.routing import DmGuard, OperatorDmRegistry, OwnerDmOnlyError, assert_owner_call
from teatree.core.models import (
    ConfigSetting,
    OnBehalfAudit,
    OperatorIdentity,
    OutboundClaim,
    SendAudit,
    ThreadBinding,
    Ticket,
)
from teatree.core.models.operator_identity import verified_identity
from teatree.core.publishing.own_message_egress import OwnMessageEgress, OwnMessageRefusedError
from teatree.mcp import services_slack
from teatree.utils.env import RUN_TASK_ENV, scoped_environ

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("slack", "owner_voice_open")]

CHANNEL = "C_REVIEW"
OWNER_DM = "D_OWNER"
OWNER = "U_OWNER"
BOT_USER = "U_BOT"
BOT_ID = "B_BOT"
HUMAN = "U_HUMAN"
BOT_TOKEN = "xoxb-bot"

ROOT_TS = "1700000000.000100"
NUDGE_TS = "1700000000.000200"
HUMAN_REPLY_TS = "1700000000.000300"
BOT_PARENT_TS = "1700000000.000400"
BOT_CHILD_TS = "1700000000.000500"
OWNER_DM_TS = "1700000000.000600"
DECOY_TS = "1700000000.000050"
REACTED_TS = "1700000000.000700"
NUDGE_TEXT = "<@U_REVIEWER> any news on this review? " + "x" * 220

# conftest refuses these two for every overlay test; the fake Slack puts the real ones back under a fake wire.
_REAL_POST_RESPONSE = SlackHttpClient._post_response
_REAL_GET = SlackHttpClient.get


def _bot(ts: str, text: str, thread_ts: str = "") -> dict[str, Any]:
    message: dict[str, Any] = {"ts": ts, "user": BOT_USER, "bot_id": BOT_ID, "text": text}
    return {**message, "thread_ts": thread_ts} if thread_ts else message


def _human(ts: str, text: str, thread_ts: str = "") -> dict[str, Any]:
    message: dict[str, Any] = {"ts": ts, "user": HUMAN, "text": text}
    return {**message, "thread_ts": thread_ts} if thread_ts else message


def _messages() -> list[dict[str, Any]]:
    return [
        {**_human(ROOT_TS, "please review", ROOT_TS), "reply_count": 2},
        _bot(NUDGE_TS, NUDGE_TEXT, ROOT_TS),
        _human(HUMAN_REPLY_TS, "on it", ROOT_TS),
        {**_bot(BOT_PARENT_TS, "digest", BOT_PARENT_TS), "reply_count": 1},
        _human(BOT_CHILD_TS, "thanks", BOT_PARENT_TS),
        _bot(OWNER_DM_TS, "a nudge in the owner DM"),
        {
            **_human(REACTED_TS, "please review !1 and !2"),
            "reactions": [
                {"name": "white_check_mark", "users": [BOT_USER], "count": 1},
                {"name": "eyes", "users": [BOT_USER], "count": 1},
                {"name": "tada", "users": [HUMAN], "count": 1},
            ],
        },
    ]


class FakeSlack:
    """Slack's wire as the docs describe it, behind a real ``SlackBotBackend``."""

    def __init__(self, *, owner_dm_only: bool = False) -> None:
        self.messages = {message["ts"]: message for message in _messages()}
        self.calls: list[tuple[str, dict[str, Any], str]] = []
        self.auth: dict[str, Any] = {"ok": True, "user_id": BOT_USER, "bot_id": BOT_ID}
        self.read_error = ""
        self.vanish_before_delete = False
        self.ignore_reaction_removal = False
        self.backend = SlackBotBackend(
            bot_token=BOT_TOKEN, user_id=OWNER, dm_channel_id=OWNER_DM, owner_dm_only=owner_dm_only
        )

    def respond(self, url: str, **kwargs: Any) -> httpx.Response:
        method = url.rsplit("/", maxsplit=1)[-1]
        payload = dict(kwargs.get("json") or kwargs.get("params") or {})
        self.calls.append((method, payload, str(kwargs.get("headers", {}).get("Authorization", ""))))
        return httpx.Response(200, json=self._answer(method, payload), request=httpx.Request("POST", url))

    def _answer(self, method: str, payload: dict[str, Any]) -> dict[str, Any]:
        answers = {
            "auth.test": lambda: self.auth,
            "conversations.history": lambda: {"ok": True, "messages": [self._top_level(payload.get("latest", ""))]},
            "reactions.get": lambda: self._reacted(payload["timestamp"]),
            "reactions.remove": lambda: self._unreact(payload["timestamp"], payload["name"]),
            "conversations.replies": lambda: self._thread(payload["ts"]),
            "chat.delete": lambda: self._delete(payload["ts"]),
        }
        if method in answers:
            return answers[method]()
        if method == "chat.update":
            self.messages[payload["ts"]]["text"] = payload["text"]
        return {"ok": True, "channel": payload.get("channel", ""), "ts": payload.get("ts", "")}

    def _reacted(self, ts: str) -> dict[str, Any]:
        message = self.messages.get(ts)
        return {"ok": True, "message": message} if message else {"ok": False, "error": "message_not_found"}

    def _top_level(self, ts: str) -> dict[str, Any]:
        message = self.messages.get(ts)
        if message is None or message.get("thread_ts", ts) != ts:
            return _bot(DECOY_TS, "older")
        return message

    def _thread(self, ts: str) -> dict[str, Any]:
        message = self.messages.get(ts)
        if self.read_error:
            return {"ok": False, "error": self.read_error}
        if message is None:
            return {"ok": False, "error": "thread_not_found"}
        root = message.get("thread_ts", ts)
        thread = [self.messages[root]] if root in self.messages else [message]
        thread += [m for m in self.messages.values() if m.get("thread_ts") == root and m["ts"] != root]
        return {"ok": True, "messages": thread}

    def _delete(self, ts: str) -> dict[str, Any]:
        if self.vanish_before_delete:
            self.messages.pop(ts, None)
        if self.messages.pop(ts, None) is None:
            return {"ok": False, "error": "message_not_found"}
        return {"ok": True, "channel": CHANNEL, "ts": ts}

    def _unreact(self, ts: str, emoji: str) -> dict[str, Any]:
        reaction = next((r for r in self.messages[ts].get("reactions", []) if r["name"] == emoji), None)
        if reaction is None or BOT_USER not in reaction["users"]:
            return {"ok": False, "error": "no_reaction"}
        if not self.ignore_reaction_removal:
            reaction["users"].remove(BOT_USER)
        return {"ok": True}

    def emojis_by(self, ts: str, user: str) -> list[str]:
        return [r["name"] for r in self.messages[ts].get("reactions", []) if user in r["users"]]

    def wire(self, method: str) -> list[dict[str, Any]]:
        return [payload for name, payload, _ in self.calls if name == method]

    def tokens(self, method: str) -> list[str]:
        return [token for name, _, token in self.calls if name == method]


@pytest.fixture
def slack(monkeypatch: pytest.MonkeyPatch) -> Iterator[FakeSlack]:
    workspace = FakeSlack()
    monkeypatch.setattr(SlackHttpClient, "_post_response", _REAL_POST_RESPONSE)
    monkeypatch.setattr(SlackHttpClient, "get", _REAL_GET)
    monkeypatch.setattr(
        "teatree.core.management.commands.post.messaging_from_overlay", lambda _overlay=None: workspace.backend
    )
    ConfigSetting.objects.set_value("overlays", {"acme": {"slack_user_id": OWNER}})
    ConfigSetting.objects.set_value("send_proxy_allowlist", [f"slack:{CHANNEL}"])
    with (
        patch.object(slack_http.httpx, "post", workspace.respond),
        patch.object(slack_http.httpx, "get", workspace.respond),
    ):
        yield workspace


@pytest.fixture(autouse=True)
def requester_owns_these_threads() -> Iterator[None]:
    user = get_user_model().objects.create_user(username=OWNER)
    OperatorIdentity.objects.create(user=user, platform="gitlab", handle=OWNER)
    OperatorIdentity.objects.create(user=user, platform="slack", handle=OWNER)
    ticket = Ticket.objects.create(requested_by=f"slack:{OWNER}")
    for channel in (CHANNEL, OWNER_DM):
        for root in (ROOT_TS, BOT_PARENT_TS, OWNER_DM_TS, REACTED_TS):
            ThreadBinding.bind(ticket=ticket, channel=channel, thread_ts=root)
    with verified_identity(f"slack:{OWNER}"), scoped_environ(remove=(RUN_TASK_ENV,)):
        yield


@pytest.fixture
def owner_voice_open(monkeypatch: pytest.MonkeyPatch) -> None:
    for seam in ("action_held", "owner_voice_forbidden"):
        monkeypatch.setattr(f"teatree.core.on_behalf_gate_recorded.{seam}", lambda *_a, **_k: False)


def _delete(*extra: str, ts: str = NUDGE_TS, channel: str = CHANNEL) -> str:
    return call_command("post", "delete", "--channel", channel, "--ts", ts, *extra)


def _edit(text: str, *extra: str, ts: str = NUDGE_TS, channel: str = CHANNEL) -> str:
    return call_command("post", "edit", "--channel", channel, "--ts", ts, "--text", text, *extra)


def _refused(action: Any, capsys: pytest.CaptureFixture[str], code: int = 1) -> str:
    with pytest.raises(SystemExit) as exit_info:
        action()
    assert exit_info.value.code == code
    return capsys.readouterr().err


class TestDelete:
    def test_a_bot_authored_reply_is_deleted_under_the_bot_token(self, slack: FakeSlack) -> None:
        answer = _delete()

        assert slack.wire("chat.delete") == [{"channel": CHANNEL, "ts": NUDGE_TS}]
        assert slack.tokens("chat.delete") == [f"Bearer {BOT_TOKEN}"]
        assert NUDGE_TS not in slack.messages
        assert f"deleted channel={CHANNEL} ts={NUDGE_TS} thread={ROOT_TS}" in answer
        assert NUDGE_TEXT[:80] in answer
        assert NUDGE_TEXT[:81] not in answer
        assert "'ok': True" in answer

    def test_the_exact_message_is_read_not_the_older_one_history_would_return(self, slack: FakeSlack) -> None:
        _delete()

        assert slack.wire("conversations.history") == []
        assert slack.wire("conversations.replies")[0]["ts"] == NUDGE_TS

    def test_the_full_text_is_recorded_before_it_goes(self) -> None:
        _delete()

        row = SendAudit.objects.get(action="guard:cli_post_delete")
        assert (row.channel, row.destination, row.payload_summary) == ("slack", f"{CHANNEL}/{NUDGE_TS}", NUDGE_TEXT)
        assert len(NUDGE_TEXT) > 200
        assert OnBehalfAudit.objects.filter(action="cli_post_delete").count() == 0

    def test_a_message_by_someone_else_is_refused_and_nothing_is_called(
        self, slack: FakeSlack, capsys: pytest.CaptureFixture[str]
    ) -> None:
        error = _refused(lambda: _delete(ts=HUMAN_REPLY_TS), capsys)

        assert f"is not provably the factory bot's own (author {HUMAN})" in error
        assert slack.wire("chat.delete") == []
        assert HUMAN_REPLY_TS in slack.messages
        assert not SendAudit.objects.filter(action="guard:cli_post_delete").exists()

    def test_an_unresolved_bot_identity_refuses(self, slack: FakeSlack, capsys: pytest.CaptureFixture[str]) -> None:
        slack.auth = {"ok": False, "error": "invalid_auth"}

        error = _refused(_delete, capsys)

        assert "not provably the factory bot's own" in error
        assert slack.wire("chat.delete") == []

    def test_dry_run_calls_nothing_and_prints_what_it_would_delete(self, slack: FakeSlack) -> None:
        answer = _delete("--dry-run")

        assert f"would delete channel={CHANNEL} ts={NUDGE_TS} thread={ROOT_TS}" in answer
        assert NUDGE_TEXT[:80] in answer
        assert slack.wire("chat.delete") == []
        assert not SendAudit.objects.filter(action="guard:cli_post_delete").exists()

    def test_dry_run_still_refuses_a_message_that_is_not_the_bots(self, capsys: pytest.CaptureFixture[str]) -> None:
        error = _refused(lambda: _delete("--dry-run", ts=HUMAN_REPLY_TS), capsys)

        assert "not provably the factory bot's own" in error

    def test_an_already_gone_message_is_a_clean_answer(self, slack: FakeSlack) -> None:
        slack.messages.pop(NUDGE_TS)

        answer = _delete()

        assert answer == f"already gone: no message {NUDGE_TS} in {CHANNEL}, nothing to delete"
        assert slack.wire("chat.delete") == []

    def test_a_message_that_vanishes_between_read_and_delete_is_also_already_gone(self, slack: FakeSlack) -> None:
        slack.vanish_before_delete = True

        assert _delete().startswith("already gone")
        assert len(slack.wire("chat.delete")) == 1

    def test_a_thread_parent_with_a_human_reply_is_refused(
        self, slack: FakeSlack, capsys: pytest.CaptureFixture[str]
    ) -> None:
        error = _refused(lambda: _delete(ts=BOT_PARENT_TS), capsys)

        assert "thread parent that still has replies by a human" in error
        assert slack.wire("chat.delete") == []

    def test_a_thread_parent_with_only_bot_replies_is_deleted(self, slack: FakeSlack) -> None:
        slack.messages[BOT_CHILD_TS] = _bot(BOT_CHILD_TS, "bot follow-up", BOT_PARENT_TS)

        _delete(ts=BOT_PARENT_TS)

        assert slack.wire("chat.delete") == [{"channel": CHANNEL, "ts": BOT_PARENT_TS}]

    def test_a_parent_whose_replies_cannot_all_be_read_is_refused(
        self, slack: FakeSlack, capsys: pytest.CaptureFixture[str]
    ) -> None:
        slack.messages.pop(BOT_CHILD_TS)

        error = _refused(lambda: _delete(ts=BOT_PARENT_TS), capsys)

        assert "replies could not be read in full" in error
        assert slack.wire("chat.delete") == []

    def test_an_unreadable_message_is_a_loud_failure_not_a_clean_answer(
        self, slack: FakeSlack, capsys: pytest.CaptureFixture[str]
    ) -> None:
        slack.read_error = "channel_not_found"

        error = _refused(_delete, capsys)

        assert "channel_not_found" in error
        assert "already gone" not in error
        assert slack.wire("chat.delete") == []

    def test_an_audit_row_that_cannot_be_written_stops_the_delete(
        self, slack: FakeSlack, capsys: pytest.CaptureFixture[str]
    ) -> None:
        with patch("teatree.core.publishing.own_message_egress.record_allowed_write", return_value=None):
            error = _refused(_delete, capsys)

        assert "old text could not be recorded" in error
        assert slack.wire("chat.delete") == []
        assert NUDGE_TS in slack.messages

    def test_a_forbidding_posture_blocks_a_channel_delete(
        self, slack: FakeSlack, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        for seam in ("action_held", "owner_voice_forbidden"):
            monkeypatch.setattr(f"teatree.core.on_behalf_gate_recorded.{seam}", lambda *_a, **_k: True)

        error = _refused(_delete, capsys, code=2)

        assert "cli_post_delete" in error
        assert slack.wire("chat.delete") == []

    def test_the_owner_dm_is_not_gated_by_the_posture(self, slack: FakeSlack, monkeypatch: pytest.MonkeyPatch) -> None:
        for seam in ("action_held", "owner_voice_forbidden"):
            monkeypatch.setattr(f"teatree.core.on_behalf_gate_recorded.{seam}", lambda *_a, **_k: True)

        _delete(ts=OWNER_DM_TS, channel=OWNER_DM)

        assert slack.wire("chat.delete") == [{"channel": OWNER_DM, "ts": OWNER_DM_TS}]

    def test_a_channel_off_the_allowlist_is_refused_before_the_wire(
        self, slack: FakeSlack, capsys: pytest.CaptureFixture[str]
    ) -> None:
        ConfigSetting.objects.set_value("send_proxy_allowlist", [])

        error = _refused(_delete, capsys, code=2)

        assert "allowlist" in error
        assert slack.wire("chat.delete") == []

    def test_an_owner_restricted_bot_cannot_delete_in_a_channel(
        self, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
    ) -> None:
        restricted = FakeSlack(owner_dm_only=True)
        monkeypatch.setattr(
            "teatree.core.management.commands.post.messaging_from_overlay", lambda _overlay=None: restricted.backend
        )

        error = _refused(_delete, capsys)

        assert CHANNEL in error
        assert restricted.wire("chat.delete") == []

    def test_the_owner_restricted_call_guard_names_chat_delete(self) -> None:
        guard = DmGuard(restricted=True, dm_channel_id=OWNER_DM, user_id=OWNER, operators=OperatorDmRegistry())

        with pytest.raises(OwnerDmOnlyError):
            assert_owner_call("chat.delete", {"channel": CHANNEL}, guard=guard)

    @pytest.mark.parametrize("blank", ["channel", "ts"])
    def test_a_blank_locator_is_a_usage_error(self, blank: str, capsys: pytest.CaptureFixture[str]) -> None:
        arguments = {"channel": CHANNEL, "ts": NUDGE_TS, blank: ""}

        error = _refused(lambda: call_command("post", "delete", **arguments), capsys, code=2)

        assert f"--{blank} must not be empty" in error


class TestEdit:
    def test_a_bot_authored_message_is_edited_under_the_bot_token(self, slack: FakeSlack) -> None:
        answer = _edit("still waiting on a review")

        [update] = slack.wire("chat.update")
        assert (update["channel"], update["ts"], update["text"]) == (CHANNEL, NUDGE_TS, "still waiting on a review")
        assert update["blocks"] == [
            {"type": "section", "text": {"type": "mrkdwn", "text": "still waiting on a review"}}
        ]
        assert slack.tokens("chat.update") == [f"Bearer {BOT_TOKEN}"]
        assert f"edited channel={CHANNEL} ts={NUDGE_TS} thread={ROOT_TS}" in answer

    def test_the_previous_text_is_recorded_in_full_before_the_edit(self) -> None:
        _edit("new words")

        row = SendAudit.objects.get(action="guard:cli_post_edit")
        assert (row.destination, row.payload_summary) == (f"{CHANNEL}/{NUDGE_TS}", NUDGE_TEXT)

    def test_a_message_by_someone_else_is_not_edited(
        self, slack: FakeSlack, capsys: pytest.CaptureFixture[str]
    ) -> None:
        error = _refused(lambda: _edit("hijacked", ts=HUMAN_REPLY_TS), capsys)

        assert "not provably the factory bot's own" in error
        assert slack.wire("chat.update") == []

    def test_dry_run_edits_nothing(self, slack: FakeSlack) -> None:
        answer = _edit("new words", "--dry-run")

        assert f"would edit channel={CHANNEL} ts={NUDGE_TS} thread={ROOT_TS}" in answer
        assert "new words" in answer
        assert slack.wire("chat.update") == []

    def test_a_thread_parent_with_human_replies_can_be_edited(self, slack: FakeSlack) -> None:
        _edit("digest, revised", ts=BOT_PARENT_TS)

        assert slack.wire("chat.update")[0]["ts"] == BOT_PARENT_TS

    def test_editing_a_message_that_is_gone_fails_because_nothing_was_edited(
        self, slack: FakeSlack, capsys: pytest.CaptureFixture[str]
    ) -> None:
        slack.messages.pop(NUDGE_TS)

        error = _refused(lambda: _edit("new words"), capsys)

        assert "already gone" in error

    def test_a_blank_text_is_a_usage_error(self, capsys: pytest.CaptureFixture[str]) -> None:
        error = _refused(lambda: _edit("  "), capsys, code=2)

        assert "--text must not be empty" in error


def _remove_reaction(slack: FakeSlack, emoji: str) -> None:
    OwnMessageEgress(slack.backend).remove_own_reaction(
        channel=CHANNEL, ts=REACTED_TS, emoji=emoji, target="mr", action=f"broadcast_outcome_reaction:{emoji}:removed"
    )


class TestRemoveOwnReaction:
    def test_the_bots_own_reaction_is_removed_under_the_bot_token_and_read_back(self, slack: FakeSlack) -> None:
        _remove_reaction(slack, "white_check_mark")

        assert slack.wire("reactions.remove") == [
            {"channel": CHANNEL, "timestamp": REACTED_TS, "name": "white_check_mark"}
        ]
        assert slack.tokens("reactions.remove") == [f"Bearer {BOT_TOKEN}"]
        assert slack.emojis_by(REACTED_TS, BOT_USER) == ["eyes"]
        assert [call["timestamp"] for call in slack.wire("reactions.get")] == [REACTED_TS, REACTED_TS]

    @pytest.mark.parametrize("emoji", ["tada", "question"])
    def test_a_reaction_the_bot_did_not_place_is_refused_and_nothing_is_called(
        self, slack: FakeSlack, emoji: str
    ) -> None:
        with pytest.raises(OwnMessageRefusedError, match="not the factory bot's own"):
            _remove_reaction(slack, emoji)

        assert slack.wire("reactions.remove") == []
        assert slack.emojis_by(REACTED_TS, HUMAN) == ["tada"]

    def test_a_removal_slack_did_not_apply_is_reported(self, slack: FakeSlack) -> None:
        slack.ignore_reaction_removal = True

        with pytest.raises(OwnMessageRefusedError, match="still on"):
            _remove_reaction(slack, "white_check_mark")

    def test_an_unresolved_bot_identity_refuses(self, slack: FakeSlack) -> None:
        slack.auth = {"ok": False, "error": "invalid_auth"}

        with pytest.raises(OwnMessageRefusedError):
            _remove_reaction(slack, "white_check_mark")

        assert slack.wire("reactions.remove") == []


def _unreact(emoji: str, *extra: str, ts: str = REACTED_TS, channel: str = CHANNEL) -> str:
    return call_command("post", "unreact", "--channel", channel, "--ts", ts, "--emoji", emoji, *extra)


def _bot_reaction_on(slack: FakeSlack, ts: str, emoji: str = "eyes") -> None:
    slack.messages[ts].setdefault("reactions", []).append({"name": emoji, "users": [BOT_USER], "count": 1})


def _ledger_row(emoji: str, ts: str = REACTED_TS) -> OutboundClaim:
    return OutboundClaim.objects.get(idempotency_key=OutboundClaim.reaction_key(CHANNEL, ts, emoji))


class TestUnreact:
    def test_the_bots_own_reaction_is_taken_back_and_the_undo_is_on_its_ledger_row(self, slack: FakeSlack) -> None:
        OutboundClaim.objects.record_reaction(channel=CHANNEL, ts=REACTED_TS, emoji="eyes")

        answer = _unreact(":eyes:")

        assert slack.wire("reactions.remove") == [{"channel": CHANNEL, "timestamp": REACTED_TS, "name": "eyes"}]
        assert slack.tokens("reactions.remove") == [f"Bearer {BOT_TOKEN}"]
        assert slack.emojis_by(REACTED_TS, BOT_USER) == ["white_check_mark"]
        assert f"removed :eyes: from channel={CHANNEL} ts={REACTED_TS}" in answer
        row = _ledger_row("eyes")
        assert row.undone_at is not None
        assert row.undone_by == "cli_post_unreact"
        audit = SendAudit.objects.get(action="guard:cli_post_unreact")
        assert (audit.destination, audit.payload_summary) == (f"{CHANNEL}/{REACTED_TS}", ":eyes:")

    def test_a_reaction_someone_else_placed_is_refused(
        self, slack: FakeSlack, capsys: pytest.CaptureFixture[str]
    ) -> None:
        error = _refused(lambda: _unreact("tada"), capsys)

        assert "not the factory bot's own reaction" in error
        assert slack.wire("reactions.remove") == []
        assert slack.emojis_by(REACTED_TS, HUMAN) == ["tada"]

    def test_a_reaction_on_a_thread_reply_is_taken_back(self, slack: FakeSlack) -> None:
        _bot_reaction_on(slack, HUMAN_REPLY_TS)

        _unreact("eyes", ts=HUMAN_REPLY_TS)

        assert slack.emojis_by(HUMAN_REPLY_TS, BOT_USER) == []

    def test_a_reaction_in_the_owner_dm_is_not_gated_by_the_posture(
        self, slack: FakeSlack, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        for seam in ("action_held", "owner_voice_forbidden"):
            monkeypatch.setattr(f"teatree.core.on_behalf_gate_recorded.{seam}", lambda *_a, **_k: True)
        _bot_reaction_on(slack, OWNER_DM_TS, "white_check_mark")

        _unreact("white_check_mark", ts=OWNER_DM_TS, channel=OWNER_DM)

        assert slack.emojis_by(OWNER_DM_TS, BOT_USER) == []

    def test_dry_run_removes_nothing(self, slack: FakeSlack) -> None:
        answer = _unreact("eyes", "--dry-run")

        assert f"would remove :eyes: from channel={CHANNEL} ts={REACTED_TS}" in answer
        assert slack.wire("reactions.remove") == []

    def test_a_reaction_put_back_later_is_on_the_ledger_again(self) -> None:
        OutboundClaim.objects.record_reaction(channel=CHANNEL, ts=REACTED_TS, emoji="eyes")
        _unreact("eyes")

        OutboundClaim.objects.record_reaction(channel=CHANNEL, ts=REACTED_TS, emoji="eyes")

        assert _ledger_row("eyes").undone_at is None


def _mcp(tool: str, **arguments: str) -> dict[str, Any]:
    return async_to_sync(getattr(services_slack, f"_{tool}"))(**arguments)


@pytest.fixture
def mcp_slack(slack: FakeSlack) -> Iterator[FakeSlack]:
    with patch.object(services_slack, "_client", return_value=slack.backend):
        yield slack


class TestTheMcpUndoToolsRunTheSameChecks:
    def test_unreact_takes_back_only_the_bots_own_reaction(self, mcp_slack: FakeSlack) -> None:
        assert _mcp("slack_unreact", channel=CHANNEL, ts=REACTED_TS, emoji="eyes")["ok"] is True
        refused = _mcp("slack_unreact", channel=CHANNEL, ts=REACTED_TS, emoji="tada")

        assert refused["ok"] is False
        assert "not the factory bot's own reaction" in refused["refused"]
        assert mcp_slack.wire("reactions.remove") == [{"channel": CHANNEL, "timestamp": REACTED_TS, "name": "eyes"}]
        assert SendAudit.objects.filter(action="guard:mcp_slack_unreact").count() == 1

    def test_edit_keeps_the_old_text_and_refuses_a_message_the_bot_did_not_post(self, mcp_slack: FakeSlack) -> None:
        assert _mcp("slack_edit", channel=CHANNEL, ts=NUDGE_TS, text="revised", thread_ts=ROOT_TS)["ok"] is True
        refused = _mcp("slack_edit", channel=CHANNEL, ts=HUMAN_REPLY_TS, text="hijacked", thread_ts=ROOT_TS)

        assert "not provably the factory bot's own" in refused["refused"]
        assert [update["ts"] for update in mcp_slack.wire("chat.update")] == [NUDGE_TS]
        audit = SendAudit.objects.get(action="guard:mcp_slack_edit")
        assert (audit.destination, audit.payload_summary) == (f"{CHANNEL}/{NUDGE_TS}", NUDGE_TEXT)

    def test_delete_keeps_the_old_text_and_refuses_a_message_the_bot_did_not_post(self, mcp_slack: FakeSlack) -> None:
        assert _mcp("slack_delete", channel=CHANNEL, ts=NUDGE_TS, thread_ts=ROOT_TS)["ok"] is True
        refused = _mcp("slack_delete", channel=CHANNEL, ts=HUMAN_REPLY_TS, thread_ts=ROOT_TS)

        assert "not provably the factory bot's own" in refused["refused"]
        assert mcp_slack.wire("chat.delete") == [{"channel": CHANNEL, "ts": NUDGE_TS}]
        assert SendAudit.objects.get(action="guard:mcp_slack_delete").payload_summary == NUDGE_TEXT
