"""Every Slack egress posts the text as written: no transport inserts line breaks.

Slack wraps a paragraph by itself to the reader's window. A break inserted by
width lands in the middle of a sentence on any screen wider or narrower than
the width it was cut for, so the transport keeps the author's own breaks (one
per bullet, a blank line between paragraphs) and adds none.

The fixtures are three replies as written, before any transport wrapping.

Only the Slack HTTP boundary (``httpx``) is mocked.
"""

from dataclasses import dataclass
from typing import cast

import httpx
import pytest

from teatree.backends.slack import http as slack_http
from teatree.backends.slack.bot import SlackBotBackend
from teatree.backends.slack.react_errors import SingleEmojiBodyRefusedError

_SELF_DM = "D_SELF"

_LONG_CARD = (
    "Card 7 in full: the nightly export stops at the first invoice without an address (exit 1), so the later invoices "
    'are missing. The card cut the text at "the first invoice in".\n'
    "• apply: skip that invoice and name it in the report.\n"
    "• The fix is filed, unstarted: <https://gitlab.com/example-group/shop/-/work_items/12"
    "|export skips invoices>, no merge request yet.\n"
    "• skip: nothing changes tonight.\n"
    "I recommend apply. Question: apply it before tonight's run?"
)
_STALL_NOTICE = (
    "I can't answer right now: it has not started: no worker has picked up your message. "
    "Your message is saved and I'll answer it as soon as that is fixed."
)
_LONG_STATUS = (
    "Card 7 is recorded as apply: the export skips an invoice without an address and names it. "
    "The issue behind it, <https://gitlab.com/example-group/shop/-/work_items/12"
    "|export skips invoices>, is open, with planning task 34 queued. Not started yet: 3 tasks run before it. "
    "Whether last night's file is complete: not checked. Nothing needed from you."
)
_LONG_POSTS = [_LONG_CARD, _STALL_NOTICE, _LONG_STATUS]


@dataclass(frozen=True)
class _Call:
    json: dict[str, object]


def _capturing_post(captured: list[_Call]) -> object:
    def fake_post(url: str, **kwargs: object) -> httpx.Response:
        captured.append(_Call(json=cast("dict[str, object]", kwargs["json"])))
        return httpx.Response(200, json={"ok": True, "ts": "1.2"}, request=httpx.Request("POST", url))

    return fake_post


def _recording(calls: list[str], verb: str) -> object:
    def fake(url: str, **kwargs: object) -> httpx.Response:
        calls.append(f"{verb} {url}")
        return httpx.Response(200, json={"ok": True, "ts": "1.2"}, request=httpx.Request(verb.upper(), url))

    return fake


def _backend() -> SlackBotBackend:
    return SlackBotBackend(bot_token="xoxb-bot", user_token="xoxp-user", user_id="U_ME", dm_channel_id=_SELF_DM)


def _posted_text(captured: list[_Call]) -> str:
    return cast("str", captured[0].json["text"])


@pytest.fixture
def captured(monkeypatch: pytest.MonkeyPatch) -> list[_Call]:
    calls: list[_Call] = []
    monkeypatch.setattr(slack_http.httpx, "post", _capturing_post(calls))
    return calls


@pytest.mark.parametrize("text", _LONG_POSTS)
class TestEveryEgressPostsTheTextAsWritten:
    def test_post_reply(self, captured: list[_Call], text: str) -> None:
        _backend().post_reply(channel="C_TEAM", ts="1.0", text=text)

        assert _posted_text(captured) == text

    def test_post_message(self, captured: list[_Call], text: str) -> None:
        _backend().post_message(channel="C_TEAM", text=text)

        assert _posted_text(captured) == text

    def test_post_routed(self, captured: list[_Call], text: str) -> None:
        _backend().post_routed(channel="C_TEAM", text=text)

        assert _posted_text(captured) == text


class TestBlocksAndUpdates:
    def test_a_post_with_blocks_keeps_both_as_written(self, captured: list[_Call]) -> None:
        blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": _LONG_STATUS}}]

        _backend().post_message(channel="C_TEAM", text=_LONG_STATUS, blocks=blocks)

        assert _posted_text(captured) == _LONG_STATUS
        assert captured[0].json["blocks"] == blocks

    def test_an_update_sends_its_text_and_blocks_as_written(self, captured: list[_Call]) -> None:
        blocks = [{"type": "section", "text": {"type": "mrkdwn", "text": "Done"}}]

        _backend().update_message(channel=_SELF_DM, ts="1.0", text=_LONG_STATUS, blocks=blocks)

        assert captured[0].json == {"channel": _SELF_DM, "ts": "1.0", "text": _LONG_STATUS, "blocks": blocks}


class TestALiteralNulMarkerPostsAsText:
    """A body carrying a ``NUL<n>NUL`` run reaches Slack unchanged and never raises in the transport."""

    def test_a_marker_after_prose(self, captured: list[_Call]) -> None:
        body = f"{_STALL_NOTICE} \x0099\x00"

        _backend().post_message(channel="C_TEAM", text=body)

        assert _posted_text(captured) == body

    def test_a_digit_run_past_the_int_conversion_cap(self, captured: list[_Call]) -> None:
        body = "\x00" + "1" * 4301 + "\x00"

        _backend().post_message(channel="C_TEAM", text=body)

        assert _posted_text(captured) == body


class TestGuardOrderSurvivesTheExtraction:
    """The single-emoji refusal precedes token resolution, which can fire a live ``conversations.info`` probe."""

    def test_single_emoji_is_refused_without_any_api_call(self, monkeypatch: pytest.MonkeyPatch) -> None:
        calls: list[str] = []
        monkeypatch.setattr(slack_http.httpx, "post", _recording(calls, "post"))
        monkeypatch.setattr(slack_http.httpx, "get", _recording(calls, "get"))
        with pytest.raises(SingleEmojiBodyRefusedError):
            _backend().post_message(channel="C_TEAM", text=":tada:")
        assert calls == []
