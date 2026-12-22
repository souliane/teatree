"""The user-token read of one named message: what it answers, and the four ways it cannot."""

from types import SimpleNamespace
from unittest.mock import patch

from teatree.smoke.slack_user_read import SET_THE_MESSAGE, read_named_message
from teatree.smoke.smoke_rubric import BLOCKED, FAILED, WORKED

_LINK = "https://example.slack.com/archives/D0123456789/p1700000000123456"
_TS = "1700000000.123456"
_TEXT = "a private line the evidence must never repeat"


class Workspace:
    """A fake of what the user token reads; every call is recorded with the token it carried."""

    def __init__(self, *, error: str = "", needed: str = "", messages: list[dict[str, object]] | None = None) -> None:
        self.error, self.needed = error, needed
        self.messages = messages if messages is not None else [{"ts": _TS, "user": "U1", "text": _TEXT}]
        self.calls: list[tuple[str, str]] = []

    def get(self, method: str, _params: dict[str, object], *, token: str = "") -> dict[str, object]:
        self.calls.append((method, token))
        if self.error and method.startswith("conversations."):
            return {"ok": False, "error": self.error, **({"needed": self.needed} if self.needed else {})}
        if method == "conversations.history":
            return {"ok": True, "messages": self.messages}
        if method == "conversations.replies":
            return {"ok": True, "messages": [*self.messages, {"ts": "1700000001.000001", "user": "U2", "text": "r"}]}
        return {"ok": True, "user": {"name": "ada"}}


def _read(link: str = _LINK, *, workspace: Workspace | None = None, user_auth: str = "xoxp-user"):
    fake = workspace or Workspace()
    backend = SimpleNamespace(user_token=user_auth, get=fake.get, is_noop=False)
    with patch("teatree.smoke.slack_user_read.messaging_from_overlay", return_value=backend):
        return read_named_message(link)


def test_a_message_that_is_not_named_is_blocked_with_the_exact_command_that_names_it() -> None:
    result = _read("")

    assert result.result == BLOCKED
    assert result.fix == SET_THE_MESSAGE
    assert '"smoke_slack_user_read_message": <permalink of one message>' in result.fix
    assert "config_setting set smoke_" not in result.fix


def test_an_absent_user_token_is_blocked_not_failed_and_nothing_is_read() -> None:
    workspace = Workspace()

    result = _read(workspace=workspace, user_auth="")

    assert result.result == BLOCKED
    assert "no user token" in result.evidence
    assert "slack-user-token" in result.fix
    assert workspace.calls == []


def test_a_missing_scope_fails_and_names_the_scope() -> None:
    result = _read(workspace=Workspace(error="missing_scope", needed="im:history"))

    assert result.result == FAILED
    assert "missing_scope" in result.evidence
    assert "im:history" in result.evidence + result.fix


def test_a_channel_the_user_token_cannot_read_fails_with_the_exact_error_name() -> None:
    result = _read(workspace=Workspace(error="channel_not_found"))

    assert result.result == FAILED
    assert "channel_not_found" in result.evidence


def test_a_message_that_is_not_there_fails_as_not_found() -> None:
    result = _read(workspace=Workspace(messages=[{"ts": "1700000009.000009", "user": "U1", "text": "other"}]))

    assert result.result == FAILED
    assert "not found" in result.evidence


def test_the_message_is_read_with_the_user_token_alone_and_the_evidence_holds_no_text_and_no_token() -> None:
    workspace = Workspace()

    result = _read(workspace=workspace)

    assert result.result == WORKED
    assert result.evidence == f"author U1, ts {_TS}, {len(_TEXT)} characters, 0 replies"
    assert _TEXT not in result.evidence
    assert {token for _, token in workspace.calls} == {"xoxp-user"}
    assert "xoxp" not in result.evidence + result.fix


def test_a_permalink_that_is_not_a_message_link_is_blocked_before_anything_is_read() -> None:
    workspace = Workspace()

    result = _read("not-a-link", workspace=workspace)

    assert result.result == BLOCKED
    assert workspace.calls == []
