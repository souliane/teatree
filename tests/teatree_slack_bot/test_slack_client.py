import httpx
import pytest

from teatree.slack_bot import slack_client


@pytest.fixture(autouse=True)
def _stub_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(slack_client, "_slack_token", lambda: "xoxp-test")


def _client(pages: dict[str, dict]) -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == "/api/users.list"
        return httpx.Response(200, json=pages[request.url.params.get("cursor", "")])

    return httpx.Client(transport=httpx.MockTransport(handler))


def _unreachable_client() -> httpx.Client:
    def handler(request: httpx.Request) -> httpx.Response:
        pytest.fail(f"Slack was called at {request.url.path} with no user account configured")

    return httpx.Client(transport=httpx.MockTransport(handler))


class TestTheDirectoryReadUsesTheBotAccountWhenNoUserAccountIsConfigured:
    @pytest.fixture(autouse=True)
    def _no_user_account(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(slack_client, "_slack_token", lambda: "")

    def test_a_thread_or_channel_read_refuses_before_calling_slack(self) -> None:
        with pytest.raises(slack_client.SlackAccountMissingError, match=r"conversations\.replies"):
            slack_client.read_slack_thread("C1", "1.0", client=_unreachable_client())
        with pytest.raises(slack_client.SlackAccountMissingError, match=r"conversations\.info"):
            slack_client.get_channel_name("C1", client=_unreachable_client())
