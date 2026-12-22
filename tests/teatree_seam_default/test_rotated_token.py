"""A service that refuses a rotated token gets the current one from its mounted file, once, without a restart."""

import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import NoReturn
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.test import TestCase
from slack_sdk.errors import SlackApiError
from slack_sdk.socket_mode import SocketModeClient

from teatree.backends.notion.client import NotionClient
from teatree.backends.notion.credentials import resolve_notion_token
from teatree.backends.notion.errors import NotionBadTokenError
from teatree.backends.slack import receiver
from teatree.backends.slack.http import SlackHttpClient
from teatree.core.send_proxy import read_posting_credential
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._factory_store_fakes import CANARY, FakeVenue, fake_venue
from tests._real_service_guard_kit import Refusals, install_real_service_guard
from tests._slack_socket_kit import recorded_close

SLACK_SECRET = "factory-slack-bot-token"
SLACK_APP_SECRET = "factory-slack-app-token"
NOTION_SECRET = "factory-notion-token"
ROTATED_OUT = "v1"
NOT_SERVED = "the-owners-own-token"
AUTH_FAILURE = "invalid_auth"
RATE_LIMIT = "ratelimited"
SLACK_REFUSED = httpx.Response(200, json={"ok": False, "error": "invalid_auth"})
NOTION_REFUSED = httpx.Response(401, json={"object": "error", "status": 401, "code": "unauthorized"})


class _Network:
    """The wire: answers 200 to the one token it accepts and *refusal* to every other."""

    def __init__(self, accepts: str, refusal: httpx.Response, ok: dict[str, object] | None = None) -> None:
        self.accepts = accepts
        self.refusal = refusal
        self.ok = ok or {"ok": True}
        self.tokens: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        token = request.headers["Authorization"].removeprefix("Bearer ")
        self.tokens.append(token)
        if token == self.accepts:
            return httpx.Response(200, json=self.ok)
        return httpx.Response(self.refusal.status_code, content=self.refusal.content)


def _refuse_the_wire(*_args: object, **_kwargs: object) -> NoReturn:
    msg = "no request leaves this process unless the test names the wire"
    raise RuntimeError(msg)


@pytest.fixture(autouse=True)
def no_real_services(monkeypatch: pytest.MonkeyPatch) -> Iterator[Refusals]:
    """The shared guard replaces the very Slack client methods under test, so this module guards the wire instead."""
    refusals = install_real_service_guard(monkeypatch, guard_slack_client=False)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _refuse_the_wire)
    yield refusals
    refusals.assert_none_left()


@contextmanager
def _on_the_wire(network: _Network) -> Iterator[None]:
    with patch.object(httpx.HTTPTransport, "handle_request", lambda _transport, request: network(request)):
        yield


@contextmanager
def _venue() -> Iterator[FakeVenue]:
    with fake_venue() as venue:
        yield venue
        assert venue.gcloud_calls == []


def _slack_bot() -> str:
    return read_posting_credential("host-factory/slack-bot")


def _slack_app() -> str:
    return read_posting_credential("host-factory/slack-app")


def _notion() -> str:
    return resolve_notion_token(FACTORY_OVERLAY)


def _refresh(venue: FakeVenue, secret: str, payload: str) -> None:
    venue.mount_file(secret, payload)


def _rotate(venue: FakeVenue, resolve: Callable[[], str], secret: str) -> None:
    """The consumer resolves the token as production does, then DevOps rotates the secret and its file is synced."""
    _refresh(venue, secret, "v1")
    assert resolve() == "v1"
    _refresh(venue, secret, "v2")


def _post(token: str) -> object:
    return SlackHttpClient().post(
        "chat.postMessage", token=token, json={"channel": "C1", "text": "x"}, idempotent=False
    )


def _get(token: str) -> object:
    return SlackHttpClient().get("conversations.history", token=token, params={"channel": "C1"})


@pytest.mark.real_secret_store
class TestASlackCallWithARotatedToken(TestCase):
    def test_a_post_refused_for_its_token_is_sent_again_with_the_current_one(self) -> None:
        with _venue() as venue:
            _rotate(venue, _slack_bot, SLACK_SECRET)
            network = _Network("v2", SLACK_REFUSED)
            with _on_the_wire(network):
                assert _post("v1") == {"ok": True}

            assert network.tokens == ["v1", "v2"]

    def test_a_read_refused_for_its_token_is_sent_again_with_the_current_one(self) -> None:
        with _venue() as venue:
            _rotate(venue, _slack_bot, SLACK_SECRET)
            network = _Network("v2", SLACK_REFUSED)
            with _on_the_wire(network):
                assert _get("v1") == {"ok": True}

        assert network.tokens == ["v1", "v2"]

    def test_a_refusal_that_is_not_a_token_failure_is_not_sent_again(self) -> None:
        with _venue() as venue:
            _rotate(venue, _slack_bot, SLACK_SECRET)
            network = _Network("v2", httpx.Response(200, json={"ok": False, "error": "channel_not_found"}))
            with _on_the_wire(network):
                assert _post("v1") == {"ok": False, "error": "channel_not_found"}

            assert network.tokens == ["v1"]

    def test_a_token_no_secret_manager_name_served_is_never_replaced(self) -> None:
        with _venue() as venue:
            _rotate(venue, _slack_bot, SLACK_SECRET)
            network = _Network("v2", SLACK_REFUSED)
            with _on_the_wire(network):
                assert _post("the-users-own-token") == {"ok": False, "error": "invalid_auth"}

            assert network.tokens == ["the-users-own-token"]

    def test_the_same_token_read_back_is_not_sent_a_second_time(self) -> None:
        with _venue() as venue:
            _refresh(venue, SLACK_SECRET, "revoked")
            _slack_bot()
            network = _Network("never", SLACK_REFUSED)
            with _on_the_wire(network):
                assert _post("revoked") == {"ok": False, "error": "invalid_auth"}

        assert network.tokens == ["revoked"]

    def test_a_mount_that_lost_the_secret_leaves_the_refusal_standing_and_names_the_secret(self) -> None:
        with _venue() as venue:
            _refresh(venue, SLACK_SECRET, CANARY)
            _slack_bot()
            (venue.mount / SLACK_SECRET).unlink()
            network = _Network("never", SLACK_REFUSED)
            with _on_the_wire(network), self.assertLogs("teatree.secret_store.secret_manager", "WARNING") as logged:
                assert _post(CANARY) == {"ok": False, "error": "invalid_auth"}

        assert SLACK_SECRET in "".join(logged.output)
        assert CANARY not in "".join(logged.output)

    def test_off_the_venue_a_refused_token_is_left_alone(self) -> None:
        with fake_venue(mounted=False) as venue:
            network = _Network("v2", SLACK_REFUSED)
            with _on_the_wire(network):
                assert _post("v1") == {"ok": False, "error": "invalid_auth"}

            assert venue.gcloud_calls == []
        assert network.tokens == ["v1"]


def _refusal(error: str) -> SlackApiError:
    return SlackApiError("Slack refused the connection", {"ok": False, "error": error})


def _listen(app_token: str, connect: Callable[[SocketModeClient], None]) -> MagicMock:
    stopped = threading.Event()
    stopped.set()
    with (
        TemporaryDirectory() as tmp,
        patch.object(SocketModeClient, "connect", connect),
        recorded_close() as closed,
        patch.object(receiver, "_probe_own_identity", return_value=None),
    ):
        queues = receiver.QueuePaths(events=Path(tmp) / "events", reactions=Path(tmp) / "reactions")
        receiver._run_single_overlay(overlay=("t3-teatree", app_token, "xoxb-bot"), queues=queues, stop_event=stopped)
    return closed


@pytest.mark.real_secret_store
class TestTheSlackListenerWithARotatedAppToken(TestCase):
    @staticmethod
    def _refusing_all_but(accepted: str, tried: list[str]) -> Callable[[SocketModeClient], None]:
        def connect(client: SocketModeClient) -> None:
            tried.append(client.app_token)
            if client.app_token != accepted:
                raise _refusal(AUTH_FAILURE)

        return connect

    def test_a_connect_slack_accepts_is_the_only_one(self) -> None:
        tried: list[str] = []
        with _venue() as venue:
            _rotate(venue, _slack_app, SLACK_APP_SECRET)

            closed = _listen("v1", self._refusing_all_but("v1", tried))
        assert tried == ["v1"]
        assert closed.call_count == 1

    def test_a_refused_connect_is_made_again_with_the_current_app_token_and_the_refused_client_is_closed(self) -> None:
        tried: list[str] = []
        with _venue() as venue:
            _rotate(venue, _slack_app, SLACK_APP_SECRET)

            closed = _listen("v1", self._refusing_all_but("v2", tried))
        assert tried == ["v1", "v2"]
        assert closed.call_count == 2

    def test_the_client_made_again_keeps_the_message_listeners_core_registered_on_the_refused_one(self) -> None:
        listeners: list[tuple[object, ...]] = []

        def connect(client: SocketModeClient) -> None:
            listeners.append(tuple(client.message_listeners))
            if client.app_token != "v2":
                raise _refusal(AUTH_FAILURE)

        with _venue() as venue:
            _rotate(venue, _slack_app, SLACK_APP_SECRET)

            _listen("v1", connect)

        refused, again = listeners
        assert refused
        assert again == refused

    def test_an_app_token_no_secret_manager_name_served_still_fails_the_connect(self) -> None:
        tried: list[str] = []
        with _venue() as venue:
            _rotate(venue, _slack_app, SLACK_APP_SECRET)

            with pytest.raises(SlackApiError):
                _listen("a-hand-typed-token", self._refusing_all_but("v2", tried))

        assert tried == ["a-hand-typed-token"]

    def test_a_refusal_that_is_no_token_failure_is_not_made_again(self) -> None:
        def connect(_client: SocketModeClient) -> None:
            raise _refusal(RATE_LIMIT)

        with _venue() as venue:
            _rotate(venue, _slack_app, SLACK_APP_SECRET)

            with pytest.raises(SlackApiError):
                _listen("v1", connect)


@pytest.mark.real_secret_store
class TestANotionCallWithARotatedToken(TestCase):
    def test_a_call_refused_for_its_token_is_sent_again_with_the_current_one(self) -> None:
        with _venue() as venue:
            _rotate(venue, _notion, NOTION_SECRET)
            network = _Network("v2", NOTION_REFUSED, ok={"object": "user", "id": "bot"})
            with _on_the_wire(network):
                assert NotionClient(token=ROTATED_OUT).whoami() == {"object": "user", "id": "bot"}

            assert network.tokens == ["v1", "v2"]

    def test_a_token_no_secret_manager_name_served_still_fails_as_a_bad_token(self) -> None:
        with _venue() as venue:
            _rotate(venue, _notion, NOTION_SECRET)
            network = _Network("v2", NOTION_REFUSED)
            with _on_the_wire(network), pytest.raises(NotionBadTokenError):
                NotionClient(token=NOT_SERVED).whoami()

        assert network.tokens == [NOT_SERVED]
