import datetime as dt
import json
import socketserver
import tempfile
import threading
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from typing import ClassVar

import pytest
from django.test import TestCase

from teatree.backends.pubsub import PubsubTokenUnavailableError, PubsubTokenUnreachableError
from teatree.google_tokens.broker_client import FactoryLogsTokenSource, GitLabEventsTokenSource, UnixTokenSource
from teatree.google_tokens.leases import TokenUnavailableError
from tests.teatree_google_tokens.event_pull_kit import worker_reads_event


class SyntheticBrokerHandler(BaseHTTPRequestHandler):
    status = 200
    hangs_up = False
    payload: ClassVar[dict[str, object]] = {}
    paths: ClassVar[list[str]] = []

    def address_string(self) -> str:
        return "unix-peer"

    def do_GET(self) -> None:
        self.paths.append(self.path)
        if self.hangs_up:
            self.close_connection = True
            return
        body = json.dumps(self.payload).encode()
        self.send_response(self.status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)


@pytest.fixture
def broker() -> Iterator[tuple[Path, type[SyntheticBrokerHandler]]]:
    SyntheticBrokerHandler.status = 200
    SyntheticBrokerHandler.hangs_up = False
    SyntheticBrokerHandler.payload = {
        "access_token": "synthetic-broker-token",
        "expires_at": (dt.datetime.now(dt.UTC) + dt.timedelta(minutes=15)).isoformat(),
    }
    SyntheticBrokerHandler.paths = []
    with tempfile.TemporaryDirectory(prefix="google-token-", dir="/tmp") as directory:
        path = Path(directory) / "broker.sock"
        with socketserver.UnixStreamServer(str(path), SyntheticBrokerHandler) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield path, SyntheticBrokerHandler
            finally:
                server.shutdown()
                thread.join(timeout=3)


def test_an_existing_broker_lease_is_read_through_the_unchanged_event_socket(
    broker: tuple[Path, type[SyntheticBrokerHandler]], monkeypatch: pytest.MonkeyPatch
) -> None:
    path, handler = broker
    monkeypatch.setenv("HTTP_PROXY", "http://elsewhere.invalid")
    lease = UnixTokenSource(path).read()

    assert lease.access_token == "synthetic-broker-token"
    assert handler.paths == ["/tokens/gitlab-events"]
    assert {entry.name for entry in path.parent.iterdir()} == {"broker.sock"}


@pytest.mark.parametrize("status", [403, 500])
def test_broker_refusals_expose_no_body_or_token(
    broker: tuple[Path, type[SyntheticBrokerHandler]], status: int
) -> None:
    path, handler = broker
    handler.status = status

    with pytest.raises(TokenUnavailableError) as caught:
        UnixTokenSource(path).read()

    assert "synthetic-broker-token" not in str(caught.value)


@pytest.mark.parametrize("payload", [{}, {"access_token": 123, "expires_at": "invalid"}])
def test_malformed_broker_replies_are_refused(
    broker: tuple[Path, type[SyntheticBrokerHandler]], payload: dict[str, object]
) -> None:
    path, handler = broker
    handler.payload = payload

    with pytest.raises(TokenUnavailableError):
        UnixTokenSource(path).read()


def test_oversized_broker_replies_are_refused(broker: tuple[Path, type[SyntheticBrokerHandler]]) -> None:
    path, handler = broker
    handler.payload["access_token"] = "synthetic-" * 3000

    with pytest.raises(TokenUnavailableError, match="oversized"):
        UnixTokenSource(path).read()


def test_the_gitlab_events_token_is_read_from_its_own_route(broker: tuple[Path, type[SyntheticBrokerHandler]]) -> None:
    path, handler = broker

    assert GitLabEventsTokenSource(path).read() == "synthetic-broker-token"
    assert handler.paths == ["/tokens/gitlab-events"]


def test_the_factory_logs_token_is_read_from_its_own_route(broker: tuple[Path, type[SyntheticBrokerHandler]]) -> None:
    path, handler = broker

    assert FactoryLogsTokenSource(path).read() == "synthetic-broker-token"
    assert handler.paths == ["/tokens/factory-logs"]


def test_a_factory_logs_refusal_is_a_token_error_without_the_body(
    broker: tuple[Path, type[SyntheticBrokerHandler]],
) -> None:
    path, handler = broker
    handler.status = 403

    with pytest.raises(TokenUnavailableError) as caught:
        FactoryLogsTokenSource(path).read()

    assert "synthetic-broker-token" not in str(caught.value)


@pytest.mark.parametrize("status", [401, 403, 404])
def test_a_gitlab_events_refusal_reaches_the_pull_as_its_own_error_without_the_body(
    broker: tuple[Path, type[SyntheticBrokerHandler]], status: int
) -> None:
    path, handler = broker
    handler.status = status

    with pytest.raises(PubsubTokenUnavailableError) as caught:
        GitLabEventsTokenSource(path).read()

    assert not isinstance(caught.value, PubsubTokenUnreachableError)
    assert "synthetic-broker-token" not in str(caught.value)


def test_an_invalid_gitlab_events_lease_is_a_refusal(broker: tuple[Path, type[SyntheticBrokerHandler]]) -> None:
    path, handler = broker
    handler.payload = {}

    with pytest.raises(PubsubTokenUnavailableError) as caught:
        GitLabEventsTokenSource(path).read()

    assert not isinstance(caught.value, PubsubTokenUnreachableError)


@pytest.mark.parametrize("status", [500, 503])
def test_a_failing_gitlab_events_broker_is_unreachable_without_the_body(
    broker: tuple[Path, type[SyntheticBrokerHandler]], status: int
) -> None:
    path, handler = broker
    handler.status = status

    with pytest.raises(PubsubTokenUnreachableError) as caught:
        GitLabEventsTokenSource(path).read()

    assert "synthetic-broker-token" not in str(caught.value)


def test_a_gitlab_events_broker_that_hangs_up_is_unreachable(broker: tuple[Path, type[SyntheticBrokerHandler]]) -> None:
    path, handler = broker
    handler.hangs_up = True

    with pytest.raises(PubsubTokenUnreachableError):
        GitLabEventsTokenSource(path).read()


class TestWorkerEventReads(TestCase):
    @pytest.fixture(autouse=True)
    def event_inputs(self, broker, monkeypatch):
        self.broker = broker
        self.monkeypatch = monkeypatch

    def test_worker_reads_a_gitlab_event_through_the_prior_broker_wire_shape(self):
        path, handler = self.broker
        worker_reads_event(path, self.monkeypatch)
        assert handler.paths == ["/tokens/gitlab-events"]
