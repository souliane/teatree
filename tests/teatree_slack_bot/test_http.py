"""Tests for the shared HTTP-client seam used by the REST leaves.

``client_or_default`` decides whether a leaf *owns* the client it uses. The flag
is load-bearing in one direction only: reporting ``True`` for a caller-injected
client would close someone else's client out from under them — in the live merge
guard that is a single ``httpx.Client`` shared across the GitLab and Slack reads
of one guard evaluation. Nothing else in the suite asserts it.
"""

import errno
import http.server
import socket
import threading
from collections.abc import Iterator
from contextlib import AbstractContextManager
from unittest.mock import patch

import httpx
import pytest

from teatree.forge_client import gitlab_client
from teatree.slack_bot import slack_client
from teatree.slack_bot._http import client_or_default


def _always(payload: dict) -> httpx.MockTransport:
    return httpx.MockTransport(lambda request: httpx.Response(200, json=payload))


class TestClientOrDefault:
    def test_an_injected_client_is_borrowed_never_owned(self) -> None:
        with httpx.Client() as injected:
            got, owns = client_or_default(injected)
            assert got is injected
            assert owns is False

    def test_the_default_client_is_owned_and_carries_the_timeout(self) -> None:
        got, owns = client_or_default(None)
        try:
            assert owns is True
            assert got.timeout.read == pytest.approx(15.0)
            assert got.follow_redirects is True
        finally:
            got.close()


class TestBorrowedClientsSurviveTheLeaves:
    """A borrowed client must still be usable after a leaf has returned."""

    @pytest.fixture(autouse=True)
    def _stub_tokens(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(gitlab_client, "_gitlab_token", lambda: "glpat-test")
        monkeypatch.setattr(slack_client, "_slack_token", lambda: "xoxp-test")

    def test_the_gitlab_leaf_does_not_close_a_client_it_was_given(self) -> None:
        with httpx.Client(transport=_always({"iid": 1})) as client:
            gitlab_client.get_merge_request("group/project", "1", client=client)
            assert client.is_closed is False
            gitlab_client.get_mr_approvals("group/project", "1", client=client)
            assert client.is_closed is False

    def test_the_slack_leaf_does_not_close_a_client_it_was_given(self) -> None:
        payload = {"ok": True, "messages": [], "channel": {"name": "review-team"}}
        with httpx.Client(transport=_always(payload)) as client:
            slack_client.read_slack_thread("review-team", "ts123", client=client)
            assert client.is_closed is False
            slack_client.get_channel_name("C0123456", client=client)
            assert client.is_closed is False

    def test_one_borrowed_client_serves_both_leaves_in_a_single_guard_pass(self) -> None:
        payload = {"ok": True, "messages": [], "iid": 1, "channel": {"name": "review-team"}}
        with httpx.Client(transport=_always(payload)) as client:
            slack_client.get_channel_name("C0123456", client=client)
            gitlab_client.get_merge_request("group/project", "1", client=client)
            assert client.is_closed is False


class _Answers(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        self.send_response(200)
        self.send_header("Content-Length", "2")
        self.end_headers()
        self.wfile.write(b"ok")

    def log_message(self, *_args: object) -> None:
        pass


@pytest.fixture
def local_url() -> Iterator[str]:
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Answers)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}/"
    server.shutdown()
    server.server_close()


def _refuse_connects(count: int) -> AbstractContextManager[object]:
    real = socket.create_connection
    seen: list[None] = []

    def create_connection(
        address: tuple[str | None, int], timeout: float | None = None, source_address: tuple[str, int] | None = None
    ) -> socket.socket:
        seen.append(None)
        if len(seen) <= count:
            raise ConnectionRefusedError(errno.ECONNREFUSED, "refused")
        return real(address, timeout, source_address)

    return patch("socket.create_connection", side_effect=create_connection)


class TestTheDefaultClientRetriesAConnectThatNeverReachedTheHost:
    def test_two_refused_connects_still_return_the_response(self, local_url: str) -> None:
        client, _ = client_or_default(None)

        with _refuse_connects(2), client:
            response = client.get(local_url)

        assert (response.status_code, response.text) == (200, "ok")

    def test_four_refused_connects_raise_a_connect_error(self, local_url: str) -> None:
        client, _ = client_or_default(None)

        with _refuse_connects(4), client, pytest.raises(httpx.ConnectError):
            client.get(local_url)

    def test_a_borrowed_client_keeps_its_own_transport_and_is_not_retried(self, local_url: str) -> None:
        with httpx.Client() as injected:
            borrowed, _ = client_or_default(injected)

            with _refuse_connects(1), pytest.raises(httpx.ConnectError):
                borrowed.get(local_url)
