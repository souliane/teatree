"""The forge writer's WSGI app served on a real unix socket, with GitLab recorded at httpx."""

import json
import shutil
import socket
import socketserver
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, closing, contextmanager
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

import httpx
from django.core.handlers.wsgi import WSGIHandler
from django.core.servers.basehttp import WSGIRequestHandler
from django.db import connections
from django.db.backends.base.base import BaseDatabaseWrapper
from django.test import override_settings

from teatree.forge_writer.guard import LedgerGuard, WriteGuard
from teatree.forge_writer.ledger import Entry, Ledger
from teatree.forge_writer.limits import WriteLimits
from teatree.forge_writer.secret_fetch import SecretUnreadableError
from teatree.forge_writer.slack_log import SlackLog
from teatree.forge_writer.tokens import BotTokenStore
from teatree.forge_writer.upload import MAX_REQUEST_BYTES
from teatree.utils.django_bootstrap import SESSIONLESS_MIDDLEWARE

#: The writer process's request chain: its own URLs, no browser session, requests up to the largest upload.
ROOT_URLCONF = "teatree.forge_writer.urls"
MIDDLEWARE = list(SESSIONLESS_MIDDLEWARE)
DATA_UPLOAD_MAX_MEMORY_SIZE = MAX_REQUEST_BYTES

type Wsgi = Callable[..., object]

_GATE_TIMEOUT_SECONDS = 3.0


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class GatedSecret:
    """The write secret as Secret Manager serves it: the last payload repeats, and `hold()` makes every read wait."""

    def __init__(self, *payloads: str) -> None:
        self._payloads = list(payloads)
        self._open = threading.Event()
        self._open.set()
        self._lock = threading.Lock()
        self.calls = 0

    def hold(self) -> None:
        self._open.clear()

    def release(self) -> None:
        self._open.set()

    def __call__(self) -> str:
        with self._lock:
            self.calls += 1
            payload = self._payloads.pop(0) if len(self._payloads) > 1 else self._payloads[0]
        if not self._open.wait(timeout=_GATE_TIMEOUT_SECONDS):
            msg = "the secret read was held and never released"
            raise SecretUnreadableError(msg)
        return payload


def wait_until(condition: Callable[[], bool], *, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not condition():
        if time.monotonic() > deadline:
            msg = "the condition did not become true in time"
            raise AssertionError(msg)
        time.sleep(0.01)


class CrashingTokens:
    """A token store that breaks, so the writer answers with Django's HTML 500 page instead of JSON."""

    @staticmethod
    def token_for(_project_ref: str) -> str:
        msg = "the token store broke"
        raise RuntimeError(msg)

    @staticmethod
    def path_for(_project_ref: str) -> str:
        msg = "the token store broke"
        raise RuntimeError(msg)

    @staticmethod
    def refresh_soon() -> None:
        return None


class _UnixWsgiServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, path: str, application: Wsgi, shared: dict[str, BaseDatabaseWrapper]) -> None:
        super().__init__(path, _Handler)
        self.base_environ = {"SERVER_NAME": "forge-writer", "SERVER_PORT": "0", "SCRIPT_NAME": ""}
        self.application = application
        self.shared = shared

    def get_app(self) -> Wsgi:
        return self.application

    def process_request_thread(self, request: socket.socket, client_address: object) -> None:
        # Django's own live server does the same: an in-memory test database is reachable only through its one connection.
        for alias, connection in self.shared.items():
            connections[alias] = connection
        super().process_request_thread(request, client_address)

    def close_request(self, request: socket.socket) -> None:
        # As Django's live server: the request thread's own connections close with it; a shared in-memory one stays.
        connections.close_all()
        super().close_request(request)


def _in_memory_connections(stack: ExitStack) -> dict[str, BaseDatabaseWrapper]:
    shared = {
        connection.alias: connection
        for connection in connections.all()
        # Only a test's open transaction locks the writer's own connection out; a test with no database access has none.
        if connection.vendor == "sqlite" and connection.is_in_memory_db() and connection.in_atomic_block
    }
    for connection in shared.values():
        connection.inc_thread_sharing()
        stack.callback(connection.dec_thread_sharing)
    return shared


class _Handler(WSGIRequestHandler):
    def handle(self) -> None:
        self.client_address = ("unix", 0)
        super().handle()

    def log_message(self, *_: object) -> None:
        return


@dataclass
class SlackAnswers:
    """What the mocked slack.com answers the writer's log line; the last answer repeats."""

    requests: list[httpx.Request] = field(default_factory=list)
    replies: list[dict[str, object] | Exception | int] = field(default_factory=lambda: [{"ok": True, "ts": "1.2"}])

    def post(self, url: str, **kwargs: object) -> httpx.Response:
        recorded = httpx.Request("POST", url, headers=kwargs.get("headers"), json=kwargs.get("json"))
        self.requests.append(recorded)
        reply = self.replies.pop(0) if len(self.replies) > 1 else self.replies[0]
        if isinstance(reply, Exception):
            raise reply
        if isinstance(reply, int):
            return httpx.Response(reply, text="oops", request=recorded)
        return httpx.Response(200, json=reply, request=recorded)

    @property
    def texts(self) -> list[str]:
        return [json.loads(request.content)["text"] for request in self.requests]


@contextmanager
def fake_slack() -> Iterator[SlackAnswers]:
    """The writer's own Slack line, for a test that builds the guard the writer builds for itself."""
    answers = SlackAnswers()
    with (
        patch("teatree.forge_writer.slack_log.fetch_secret", return_value="xoxb-test"),
        patch("teatree.forge_writer.slack_log.httpx.post", answers.post),
    ):
        yield answers


@dataclass
class Seen:
    """What reached the writer's socket, what the writer sent on to GitLab and Slack, and what it recorded."""

    ledger: Ledger
    recorded: list[Entry] = field(default_factory=list)
    socket_requests: list[dict[str, str]] = field(default_factory=list)
    gitlab: list[httpx.Request] = field(default_factory=list)
    slack: SlackAnswers = field(default_factory=SlackAnswers)


class _Recording:
    def __init__(self, application: Wsgi, seen: Seen) -> None:
        self.application = application
        self.seen = seen

    def __call__(self, environ: dict[str, object], start_response: Callable[..., object]) -> object:
        headers = {key[5:].lower(): str(value) for key, value in environ.items() if key.startswith("HTTP_")}
        self.seen.socket_requests.append({"path": str(environ["PATH_INFO"]), **headers})
        return self.application(environ, start_response)


@dataclass
class GitLabAnswers:
    """What the mocked gitlab.com answers to the writer's one call; records it either way."""

    seen: Seen
    statuses: list[int] = field(default_factory=lambda: [201])
    body: dict[str, object] = field(default_factory=lambda: {"id": 5150})
    failure: httpx.TransportError | None = None
    timeouts: list[httpx.Timeout] = field(default_factory=list)

    def request(self, method: str, url: str, **kwargs: object) -> httpx.Response:
        recorded = httpx.Request(
            method, url, headers=kwargs.get("headers"), json=kwargs.get("json"), files=kwargs.get("files")
        )
        recorded.read()
        self.seen.gitlab.append(recorded)
        self.timeouts.append(httpx.Timeout(kwargs.get("timeout")))
        if self.failure is not None:
            raise self.failure
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return httpx.Response(status, json=self.body, request=recorded)


@contextmanager
def writer_on_socket(
    *,
    tokens: object,
    limits: WriteLimits | None = None,
    slack_fetch: Callable[[], str] | None = None,
    slack_clock: Callable[[], float] = time.monotonic,
    guard: WriteGuard | None = None,
) -> Iterator[tuple[str, Seen, GitLabAnswers]]:
    """Serve the writer's WSGI app on a unix socket; yield its path, what it saw and GitLab's answers.

    The writer posts its log line only when `slack_fetch` gives it the factory bot's token.
    A `guard` built by the caller, such as the writer's own `write_guard()`, replaces the one built here.
    """
    with ExitStack() as stack:
        directory = Path(tempfile.mkdtemp(prefix="fw"))
        stack.callback(shutil.rmtree, directory, ignore_errors=True)
        path = str(directory / "writer.sock")
        ledger = Ledger(directory / "state" / "ledger.db")
        seen = Seen(ledger)
        answers = GitLabAnswers(seen)
        log = SlackLog(ledger, fetch=slack_fetch, clock=slack_clock) if slack_fetch else None
        guard = guard or LedgerGuard(ledger, limits or WriteLimits(), web_base="https://gitlab.com", log=log)
        if isinstance(tokens, BotTokenStore):
            tokens.load()
        stack.enter_context(
            override_settings(
                ROOT_URLCONF=ROOT_URLCONF,
                MIDDLEWARE=MIDDLEWARE,
                DATA_UPLOAD_MAX_MEMORY_SIZE=DATA_UPLOAD_MAX_MEMORY_SIZE,
            )
        )
        for active in (
            patch("teatree.forge_writer.views.bot_tokens", return_value=tokens),
            patch("teatree.forge_writer.views.write_guard", return_value=guard),
            patch("teatree.forge_writer.transport.pooled_http.request", answers.request),
            patch("teatree.forge_writer.slack_log.httpx.post", seen.slack.post),
        ):
            stack.enter_context(active)
        server = _UnixWsgiServer(path, _Recording(WSGIHandler(), seen), _in_memory_connections(stack))
        stack.callback(server.server_close)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        stack.callback(server.shutdown)
        stack.callback(lambda: setattr(seen, "recorded", ledger.latest(1000)))
        yield path, seen, answers


def raw_write(path: str, body: object) -> httpx.Response:
    """POST straight at the socket, the way a caller who skipped the relay would."""
    with httpx.Client(transport=httpx.HTTPTransport(uds=path), base_url="http://forge-writer") as client:
        return client.post("/v1/write", content=json.dumps(body), headers={"content-type": "application/json"})


def health(path: str) -> httpx.Response:
    with httpx.Client(transport=httpx.HTTPTransport(uds=path), base_url="http://forge-writer") as client:
        return client.get("/v1/health")


LEARNT_IDS = {
    "example-group/example-product": 1001,
    "example-group/example-client": 1002,
    "example-group/example-translations": 1003,
}
BOT_ACCOUNT = "factory-bot"


def token_store_forge(
    url: str, *, headers: dict[str, str], scopes: tuple[str, ...] = ("api",), access_level: int = 20, **_: object
) -> httpx.Response:
    """What GitLab answers the writer's token store while it learns the bot's account, scopes and role per project."""
    del headers
    request = httpx.Request("GET", url)
    if url.endswith("/personal_access_tokens/self"):
        return httpx.Response(200, json={"scopes": list(scopes), "user_id": 9}, request=request)
    if url.endswith("/user"):
        return httpx.Response(200, json={"id": 9, "username": BOT_ACCOUNT}, request=request)
    if "/members/all/" in url:
        return httpx.Response(200, json={"access_level": access_level}, request=request)
    ref = unquote(url.rsplit("/projects/", 1)[1].split("/members/")[0])
    path = ref if not ref.isdecimal() else {known: path for path, known in LEARNT_IDS.items()}[int(ref)]
    return httpx.Response(200, json={"id": LEARNT_IDS[path], "path_with_namespace": path}, request=request)


@contextmanager
def token_store_learns(*, scopes: tuple[str, ...] = ("api",), access_level: int = 20) -> Iterator[None]:
    with patch(
        "teatree.forge_client.pool.api.get",
        partial(token_store_forge, scopes=scopes, access_level=access_level),
    ):
        yield


@contextmanager
def metadata_server(*, listening: bool) -> Iterator[str]:
    """The address FACTORY_METADATA_ADDRESS points at: a socket that accepts, or a port nothing listens on."""
    with closing(socket.socket()) as server:
        server.bind(("127.0.0.1", 0))
        port = server.getsockname()[1]
        if listening:
            server.listen()
        else:
            server.close()
        yield f"127.0.0.1:{port}"
