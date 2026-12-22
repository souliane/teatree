"""Every text-bearing bot post passes one content check: a password or token shape is refused, never rewritten.

Driven through the public ``SlackBotBackend`` methods; only the Slack HTTP boundary (``httpx``) is mocked.
"""

from dataclasses import dataclass
from typing import cast

import httpx
import pytest

from teatree.backends.slack import http as slack_http
from teatree.backends.slack.bot import SlackBotBackend
from teatree.backends.slack.credential_check import SlackPostCarriesCredentialError
from teatree.types import RawAPIDict

_TOKEN = "glpat-" + "x7Q" * 8
_PASSWORD_LINE = "db_password=" + "Zr8" * 4 + "!"
_CHANNEL = "C_TEAM"


@dataclass(frozen=True)
class _Call:
    json: dict[str, object]


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[_Call]:
    calls: list[_Call] = []

    def fake_post(url: str, **kwargs: object) -> httpx.Response:
        calls.append(_Call(json=cast("dict[str, object]", kwargs["json"])))
        return httpx.Response(200, json={"ok": True, "ts": "1.2"}, request=httpx.Request("POST", url))

    monkeypatch.setattr(slack_http.httpx, "post", fake_post)
    return calls


def _backend() -> SlackBotBackend:
    return SlackBotBackend(bot_token="xoxb-bot", user_token="xoxp-user", user_id="U_ME")


def _blocks(text: str) -> list[RawAPIDict]:
    return [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]


@pytest.mark.parametrize("secret", [_TOKEN, _PASSWORD_LINE])
class TestEverySendRefusesACredential:
    def test_post_message_in_text(self, sent: list[_Call], secret: str) -> None:
        with pytest.raises(SlackPostCarriesCredentialError) as refused:
            _backend().post_message(channel=_CHANNEL, text=f"the deploy log says {secret}")
        assert sent == []
        assert secret not in str(refused.value)

    def test_post_message_in_blocks(self, sent: list[_Call], secret: str) -> None:
        with pytest.raises(SlackPostCarriesCredentialError):
            _backend().post_message(channel=_CHANNEL, text="summary", blocks=_blocks(secret))
        assert sent == []

    def test_post_routed(self, sent: list[_Call], secret: str) -> None:
        with pytest.raises(SlackPostCarriesCredentialError):
            _backend().post_routed(channel=_CHANNEL, text=secret, as_bot=True)
        assert sent == []

    def test_update_message_in_blocks(self, sent: list[_Call], secret: str) -> None:
        with pytest.raises(SlackPostCarriesCredentialError):
            _backend().update_message(channel=_CHANNEL, ts="1.0", text="edited", blocks=_blocks(secret))
        assert sent == []


class TestAnOwnerDmIsReadOnEveryStringItSends:
    @pytest.mark.parametrize("hidden", [{"value": _TOKEN}, {"url": f"https://example.com/run?{_PASSWORD_LINE}"}])
    def test_a_credential_only_in_a_button_is_refused(self, sent: list[_Call], hidden: dict[str, str]) -> None:
        button = {"type": "button", "action_id": "open", "text": {"type": "plain_text", "text": "Open"}, **hidden}
        blocks: list[RawAPIDict] = [
            {"type": "section", "text": {"type": "mrkdwn", "text": "summary"}, "accessory": button}
        ]
        owner = SlackBotBackend(bot_token="xoxb-bot", user_id="U_ME", dm_channel_id="D_OWNER", owner_dm_only=True)

        with pytest.raises(SlackPostCarriesCredentialError):
            owner.post_message(channel="D_OWNER", text="summary", blocks=blocks)
        assert sent == []


@pytest.mark.parametrize("text", ["password=Letmein!", "the new password: Letmein.", "token: s3cr3t!"])
def test_a_one_word_value_ending_in_punctuation_is_refused(sent: list[_Call], text: str) -> None:
    with pytest.raises(SlackPostCarriesCredentialError):
        _backend().post_message(channel=_CHANNEL, text=text)
    assert sent == []


class TestOrdinaryPostsGoOutAsWritten:
    def test_a_post_naming_a_token_in_prose_is_sent(self, sent: list[_Call]) -> None:
        text = "The token: expired, so the bot asks for a new one. password: see the secret store."

        _backend().post_message(channel=_CHANNEL, text=text)

        assert cast("str", sent[0].json["text"]) == text

    def test_a_value_already_redacted_is_sent(self, sent: list[_Call]) -> None:
        text = "git push failed: token=<redacted> was refused"

        _backend().post_message(channel=_CHANNEL, text=text)

        assert cast("str", sent[0].json["text"]) == text
