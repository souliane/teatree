"""A refused token is sent again with the current one when ``connectors.token_auth`` and ``connect_listener`` exist."""

import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import httpx
import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase
from slack_sdk.errors import SlackApiError
from slack_sdk.socket_mode import SocketModeClient

from teatree.backends.notion.client import NotionClient
from teatree.backends.notion.errors import NotionBadTokenError
from teatree.backends.slack import receiver
from teatree.core.overlay_loader import get_overlay
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._real_service_guard_kit import Refusals, install_real_service_guard
from tests._slack_socket_kit import recorded_close
from tests.teatree_seam_default.test_rotated_token import _get, _post, _refuse_the_wire

SLACK_REFUSED = {"ok": False, "error": "invalid_auth"}


class Wire:
    """Answers 200 to the one token it accepts and an authentication refusal to every other."""

    def __init__(self, refusal: httpx.Response) -> None:
        self.refusal = refusal
        self.tokens: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        token = request.headers["Authorization"].removeprefix("Bearer ")
        self.tokens.append(token)
        if token == "v2":
            return httpx.Response(200, json={"ok": True})
        return httpx.Response(self.refusal.status_code, content=self.refusal.content)


@pytest.fixture(autouse=True)
def no_real_services(monkeypatch: pytest.MonkeyPatch) -> Iterator[Refusals]:
    refusals = install_real_service_guard(monkeypatch, guard_slack_client=False)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", _refuse_the_wire)
    yield refusals
    refusals.assert_none_left()


@contextmanager
def secret_manager_holds_v2(wire: Wire) -> Iterator[None]:
    with (
        patch("teatree.secret_store.rotated_token.replacement_for", return_value="v2"),
        patch.object(httpx.HTTPTransport, "handle_request", lambda _transport, request: wire(request)),
    ):
        yield


def slack_wire() -> Wire:
    return Wire(httpx.Response(200, json=SLACK_REFUSED))


def whoami(token: str) -> object:
    return NotionClient(token=token).whoami()


def listen(app_token: str, tried: list[str]) -> None:
    def connect(client: SocketModeClient) -> None:
        tried.append(client.app_token)
        if client.app_token != "v2":
            refusal = "Slack refused the connection"
            raise SlackApiError(refusal, SLACK_REFUSED)

    stopped = threading.Event()
    stopped.set()
    with (
        TemporaryDirectory() as tmp,
        patch.object(SocketModeClient, "connect", connect),
        recorded_close(),
        patch.object(receiver, "_probe_own_identity", return_value=None),
    ):
        queues = receiver.QueuePaths(events=Path(tmp) / "events", reactions=Path(tmp) / "reactions")
        receiver._run_single_overlay(overlay=("t3-teatree", app_token, "xoxb-bot"), queues=queues, stop_event=stopped)


class TestARefusedTokenIsSentAgainWithTheCurrentOne(TestCase):
    def test_a_slack_post_is_sent_again(self) -> None:
        wire = slack_wire()
        with secret_manager_holds_v2(wire):
            assert _post("v1") == {"ok": True}

        assert wire.tokens == ["v1", "v2"]


class TestWithoutTheHookTheRefusalStands(TestCase):
    def setUp(self) -> None:
        connectors = get_overlay(FACTORY_OVERLAY)
        self.enterContext(patch.object(connectors, "token_auth", None))
        self.enterContext(patch.object(connectors, "connect_listener", None))

    def test_a_slack_post_is_sent_once(self) -> None:
        wire = slack_wire()
        with secret_manager_holds_v2(wire):
            assert _post("v1") == SLACK_REFUSED

        assert wire.tokens == ["v1"]

    def test_a_slack_read_is_sent_once(self) -> None:
        wire = slack_wire()
        with secret_manager_holds_v2(wire):
            assert _get("v1") == SLACK_REFUSED

        assert wire.tokens == ["v1"]

    def test_a_notion_call_is_sent_once(self) -> None:
        wire = Wire(httpx.Response(401, json={"object": "error", "status": 401, "code": "unauthorized"}))
        with secret_manager_holds_v2(wire), pytest.raises(NotionBadTokenError):
            whoami("v1")

        assert wire.tokens == ["v1"]

    def test_the_socket_mode_listener_connects_once_with_the_token_it_started_with(self) -> None:
        tried: list[str] = []
        with (
            patch("teatree.secret_store.rotated_token.replacement_for", return_value="v2"),
            pytest.raises(SlackApiError),
        ):
            listen("v1", tried)

        assert tried == ["v1"]


class TestAnUnreadableOverlayRegistry(TestCase):
    def test_a_slack_post_is_sent_once(self) -> None:
        wire = slack_wire()
        with (
            patch("teatree.core.overlay_loader.get_all_overlays", side_effect=ImproperlyConfigured("broken")),
            secret_manager_holds_v2(wire),
        ):
            assert _post("v1") == SLACK_REFUSED

        assert wire.tokens == ["v1"]

    def test_the_socket_mode_listener_connects_once(self) -> None:
        tried: list[str] = []
        with (
            patch("teatree.core.overlay_loader.get_all_overlays", side_effect=ImproperlyConfigured("broken")),
            patch("teatree.secret_store.rotated_token.replacement_for", return_value="v2"),
            pytest.raises(SlackApiError),
        ):
            listen("v1", tried)

        assert tried == ["v1"]
