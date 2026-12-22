import base64
import contextlib
import datetime as dt
import json
import logging
import os
import socket
import subprocess
import sys
import tempfile
import threading
from collections.abc import Iterator
from dataclasses import dataclass, field
from http import HTTPStatus
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest

from teatree.forge_writer.secret_fetch import fetch_secret
from teatree.google_tokens.issuer import PROJECTS_SETTING
from teatree.google_tokens.leases import TokenLease, TokenUnavailableError
from teatree.secret_store.factory_secrets import GCP_PROJECT_SETTING, REPLICA_LOCATION_SETTING
from teatree.secret_store.secret_value import SecretValueError, one_line_value
from teatree.secret_writer.backends import google_writer_account
from teatree.secret_writer.client import DEFAULT_SOCKET, SOCKET_VOLUME, PutResult, SecretWriterClient, SecretWriterError
from teatree.secret_writer.server import SecretWriterServer
from teatree.secret_writer.store import SecretManagerStore, crc32c

VALUE = "synthetic-user-token-4f1c"
ENCODED_VALUE = base64.b64encode(VALUE.encode()).decode()
VALUE_CRC32C = str(crc32c(VALUE.encode()))
GOOGLE = "https://secretmanager.googleapis.com/v1/projects/example-project/secrets"
CONTAINER = "factory-user-claude-jane-doe--max"


@dataclass
class Tokens:
    refuse: bool = False

    def read(self) -> TokenLease:
        if self.refuse:
            message = "synthetic impersonation refusal"
            raise TokenUnavailableError(message)
        return TokenLease("synthetic-access-token", dt.datetime.now(dt.UTC) + dt.timedelta(hours=1))


@dataclass
class Google:
    create_status: int = HTTPStatus.OK
    add_status: int = HTTPStatus.OK
    version: dict[str, object] = field(
        default_factory=lambda: {
            "name": f"projects/531/secrets/{CONTAINER}/versions/7",
            "clientSpecifiedPayloadChecksum": True,
        }
    )
    list_status: int = HTTPStatus.OK
    versions: list[dict[str, str]] = field(default_factory=list)
    unreachable: bool = False
    requests: list[httpx.Request] = field(default_factory=list)

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.unreachable:
            message = "synthetic outage"
            raise httpx.ConnectError(message, request=request)
        if request.url.path.endswith(":addVersion"):
            return httpx.Response(self.add_status, json=self.version)
        if request.method == "GET":
            return httpx.Response(self.list_status, json={"versions": self.versions} if self.versions else {})
        return httpx.Response(self.create_status, json={"name": f"projects/531/secrets/{CONTAINER}"})


@dataclass
class Writer:
    socket: Path
    google: Google
    tokens: Tokens
    client: SecretWriterClient

    def raw(self, method: str, path: str, **kwargs: object) -> httpx.Response:
        transport = httpx.HTTPTransport(uds=str(self.socket))
        with httpx.Client(transport=transport, base_url="http://secret-writer", trust_env=False, timeout=5) as client:
            return client.request(method, path, **kwargs)


@pytest.fixture
def caller_uid() -> Iterator[list[int]]:
    seen = [os.getuid()]
    with patch("teatree.utils.peer_checked_socket.peer_uid", side_effect=lambda _connection: seen[0]):
        yield seen


@pytest.fixture
def writer(caller_uid: list[int]) -> Iterator[Writer]:
    del caller_uid
    google, tokens = Google(), Tokens()
    store = SecretManagerStore(
        tokens, project="example-project", location="region-1", transport=httpx.MockTransport(google)
    )
    with tempfile.TemporaryDirectory(prefix="secret-writer-", dir="/tmp") as directory:
        root = Path(directory)
        root.chmod(0o755)
        path = root / "writer.sock"
        with SecretWriterServer(path, store=store, caller_uid=os.getuid()) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                yield Writer(path, google, tokens, SecretWriterClient(path, writer_uid=os.getuid()))
            finally:
                server.shutdown()
                thread.join(timeout=3)


def test_a_put_creates_the_container_then_adds_the_value_as_a_version(writer: Writer) -> None:
    result = writer.client.put("claude", "jane.doe", "max", VALUE)

    assert result == PutResult(CONTAINER, "7")
    create, add = writer.google.requests
    assert (create.method, str(create.url)) == ("POST", f"{GOOGLE}?secretId={CONTAINER}")
    assert json.loads(create.content) == {
        "replication": {"userManaged": {"replicas": [{"location": "region-1"}]}},
        "labels": {"purpose": "factory", "component": "secret-writer"},
    }
    assert (add.method, str(add.url)) == ("POST", f"{GOOGLE}/{CONTAINER}:addVersion")
    assert json.loads(add.content) == {"payload": {"data": ENCODED_VALUE, "dataCrc32c": VALUE_CRC32C}}
    assert {request.headers["Authorization"] for request in writer.google.requests} == {"Bearer synthetic-access-token"}


def test_a_gitlab_secret_is_one_container_per_person(writer: Writer) -> None:
    assert writer.client.put("gitlab", "@Jane.Doe", None, VALUE).secret == "factory-user-gitlab-jane-doe"


def test_what_a_set_up_obtained_is_stored_under_its_own_id(writer: Writer) -> None:
    assert writer.client.put_set_up("factory-github-oauth-client-secret", VALUE).secret == (
        "factory-github-oauth-client-secret"
    )


@pytest.mark.parametrize("secret", ["factory-control-db-url", "factory-user-gitlab-jane-doe", ""])
def test_a_set_up_stores_no_other_id(writer: Writer, secret: str) -> None:
    for ask in (lambda: writer.client.put_set_up(secret, VALUE), lambda: writer.client.check_set_up(secret)):
        with pytest.raises(SecretWriterError, match="not a secret a set-up stores") as refused:
            ask()

        assert refused.value.status == HTTPStatus.BAD_REQUEST
    assert writer.google.requests == []


def test_a_check_asks_google_for_nothing_but_the_writers_identity(writer: Writer) -> None:
    writer.client.check_set_up("factory-github-oauth-client-secret")
    writer.tokens.refuse = True

    with pytest.raises(SecretWriterError, match="cannot reach its Google identity"):
        writer.client.check_set_up("factory-github-oauth-client-secret")

    assert writer.google.requests == []


def test_an_existing_container_still_gets_the_new_version(writer: Writer) -> None:
    writer.google.create_status = HTTPStatus.CONFLICT

    assert writer.client.put("claude", "jane.doe", "max", VALUE) == PutResult(CONTAINER, "7")
    assert [request.url.path.endswith(":addVersion") for request in writer.google.requests] == [False, True]


def test_the_checksum_is_the_castagnoli_crc_secret_manager_verifies() -> None:
    assert crc32c(b"123456789") == 0xE3069283
    assert crc32c(b"") == 0


@pytest.mark.parametrize(
    ("kind", "handle", "label"),
    [
        ("vault", "jane", None),
        ("claude", "jane", None),
        ("gitlab", "jane", "max"),
        ("claude", "jane doe!", "max"),
        ("claude", "jane", "Max-1"),
    ],
)
def test_a_name_outside_the_grammar_is_refused_before_google(
    writer: Writer, kind: str, handle: str, label: str | None
) -> None:
    with pytest.raises(SecretWriterError) as refused:
        writer.client.put(kind, handle, label, VALUE)

    assert refused.value.status == HTTPStatus.BAD_REQUEST
    assert writer.google.requests == []


@pytest.mark.parametrize(
    ("body", "status"),
    [
        ({"kind": "claude", "handle": "jane", "label": "max", "value": ""}, HTTPStatus.BAD_REQUEST),
        ({"kind": "claude", "handle": "jane", "label": "max", "value": "a\nb"}, HTTPStatus.BAD_REQUEST),
        ({"kind": "claude", "handle": "jane", "label": "max", "value": "x", "extra": 1}, HTTPStatus.BAD_REQUEST),
        ({"kind": "claude", "handle": "jane", "label": "max"}, HTTPStatus.BAD_REQUEST),
    ],
)
def test_a_malformed_request_is_refused_before_google(writer: Writer, body: dict[str, object], status: int) -> None:
    assert writer.raw("POST", "/v1/user-secret", json=body).status_code == status
    assert writer.google.requests == []


@pytest.mark.parametrize("raw", [f"{VALUE}\n", f"{VALUE}\r\n", VALUE, "a\nb", "", "  ", "\n"])
def test_the_writer_reads_a_value_by_the_one_line_rule(writer: Writer, raw: str) -> None:
    reply = writer.raw(
        "POST", "/v1/user-secret", json={"kind": "claude", "handle": "jane", "label": "max", "value": raw}
    )

    try:
        expected = one_line_value(raw)
    except SecretValueError:
        assert reply.status_code == HTTPStatus.BAD_REQUEST
        assert writer.google.requests == []
        return
    assert reply.status_code == HTTPStatus.OK
    assert json.loads(writer.google.requests[-1].content) == {
        "payload": {"data": base64.b64encode(expected.encode()).decode(), "dataCrc32c": str(crc32c(expected.encode()))}
    }


def test_a_body_that_is_not_json_is_refused(writer: Writer) -> None:
    assert writer.raw("POST", "/v1/user-secret", content=b"kind=claude").status_code == HTTPStatus.BAD_REQUEST


def test_a_missing_content_length_is_refused_before_reading_or_storing_a_body(writer: Writer) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as raw:
        raw.settimeout(5)
        raw.connect(str(writer.socket))
        raw.sendall(b"POST /v1/user-secret HTTP/1.1\r\nHost: w\r\nConnection: close\r\n\r\n")
        response = bytearray()
        while chunk := raw.recv(4096):
            response.extend(chunk)
    header, _, body = response.partition(b"\r\n\r\n")
    assert b" 411 " in header.partition(b"\r\n")[0]
    assert json.loads(body) == {"error": "the request needs a Content-Length"}
    assert writer.google.requests == []


@pytest.mark.parametrize(("length", "status"), [("17000", b" 413 "), ("-1", b" 413 "), ("many", b" 411 ")])
def test_a_body_longer_than_the_limit_is_refused_unread(writer: Writer, length: str, status: bytes) -> None:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as raw:
        raw.settimeout(5)
        raw.connect(str(writer.socket))
        raw.sendall(f"POST /v1/user-secret HTTP/1.1\r\nHost: w\r\nContent-Length: {length}\r\n\r\n".encode())
        assert status in raw.recv(4096).partition(b"\r\n")[0]
    assert writer.google.requests == []


def test_only_the_put_and_health_routes_exist(writer: Writer) -> None:
    health = writer.raw("GET", "/v1/health")

    assert (health.status_code, health.json()) == (HTTPStatus.OK, {"status": "ok"})
    assert writer.client.healthy()
    assert writer.raw("GET", "/v1/user-secret").status_code == HTTPStatus.NOT_FOUND
    assert writer.raw("POST", "/v1/user-secrets", json={}).status_code == HTTPStatus.NOT_FOUND
    assert writer.raw("GET", "/v1/user-secret/first-version").status_code == HTTPStatus.NOT_FOUND
    assert writer.raw("POST", "/v1/user-secret/first-version", json={}).status_code == HTTPStatus.NOT_FOUND
    assert writer.raw("GET", "/").status_code == HTTPStatus.NOT_FOUND
    assert writer.raw("DELETE", "/v1/user-secret").status_code != HTTPStatus.OK
    assert writer.google.requests == []


def test_another_caller_is_refused(writer: Writer, caller_uid: list[int]) -> None:
    caller_uid[0] = os.getuid() + 1

    with pytest.raises(SecretWriterError) as refused:
        writer.client.put("claude", "jane.doe", "max", VALUE)

    assert refused.value.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert writer.google.requests == []


@pytest.mark.parametrize(
    ("fault", "status", "calls"),
    [
        ({"create_status": HTTPStatus.FORBIDDEN}, HTTPStatus.BAD_GATEWAY, 1),
        ({"add_status": HTTPStatus.INTERNAL_SERVER_ERROR}, HTTPStatus.BAD_GATEWAY, 2),
        ({"version": {"state": "ENABLED"}}, HTTPStatus.BAD_GATEWAY, 2),
        ({"version": {"name": f"projects/531/secrets/{CONTAINER}/versions/7"}}, HTTPStatus.BAD_GATEWAY, 2),
        ({"unreachable": True}, HTTPStatus.SERVICE_UNAVAILABLE, 1),
        ({}, HTTPStatus.SERVICE_UNAVAILABLE, 0),
    ],
)
def test_a_google_refusal_is_a_safe_error(writer: Writer, fault: dict[str, object], status: int, calls: int) -> None:
    vars(writer.google).update(fault)
    writer.tokens.refuse = not fault

    with pytest.raises(SecretWriterError) as refused:
        writer.client.put("claude", "jane.doe", "max", VALUE)

    assert refused.value.status == status
    assert len(writer.google.requests) == calls


def test_the_value_never_reaches_a_log_record_or_a_reply(writer: Writer, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    put = {"kind": "claude", "handle": "jane", "label": "max", "value": VALUE}
    replies = [writer.raw("POST", "/v1/user-secret", json=put)]
    writer.google.add_status = HTTPStatus.INTERNAL_SERVER_ERROR
    refused = (put, {**put, "kind": "vault", "label": None}, {**put, "value": [VALUE]})
    replies += [writer.raw("POST", "/v1/user-secret", json=body) for body in refused]

    assert [reply.status_code for reply in replies] == [200, 502, 400, 400]
    for secret in (VALUE, ENCODED_VALUE):
        assert all(secret not in reply.text for reply in replies)
        assert secret not in caplog.text
        assert all(secret not in repr(record.args) for record in caplog.records)


def _seen_at(path: Path) -> str:
    if not path.exists():
        return "absent"
    mode = oct(path.stat().st_mode & 0o777)
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as probe:
        try:
            probe.connect(str(path))
        except ConnectionRefusedError:
            return f"not listening, {mode}"
    return f"listening, {mode}"


def test_the_socket_appears_under_its_name_only_once_it_listens_with_its_mode() -> None:
    store = SecretManagerStore(
        Tokens(), project="example-project", location="region-1", transport=httpx.MockTransport(Google())
    )
    real_bind = socket.socket.bind
    seen: list[str] = []
    with tempfile.TemporaryDirectory(prefix="secret-writer-reveal-", dir="/tmp") as directory:
        root = Path(directory)
        root.chmod(0o755)
        path = root / "writer.sock"

        def bind_then_look(sock: socket.socket, address: str) -> None:
            real_bind(sock, address)
            seen.append(_seen_at(path))

        with patch.object(socket.socket, "bind", bind_then_look):
            server = SecretWriterServer(path, store=store, caller_uid=os.getuid())
        with server:
            seen.append(_seen_at(path))

    assert seen == ["absent", "listening, 0o660"]


def test_the_writer_serves_from_a_pod_shared_volume_with_the_mode_a_pod_gives_it(caller_uid: list[int]) -> None:
    del caller_uid
    store = SecretManagerStore(
        Tokens(), project="example-project", location="region-1", transport=httpx.MockTransport(Google())
    )
    with tempfile.TemporaryDirectory(prefix="secret-writer-mount-", dir="/tmp") as directory:
        mount = Path(directory)
        mount.chmod(0o2777)
        path = mount / DEFAULT_SOCKET.relative_to(SOCKET_VOLUME)
        with SecretWriterServer(path, store=store, caller_uid=os.getuid()) as server:
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                assert SecretWriterClient(path, writer_uid=os.getuid()).healthy()
                assert not path.parent.stat().st_mode & 0o022
            finally:
                server.shutdown()
                thread.join(timeout=3)


def test_a_socket_served_by_another_account_receives_nothing(caller_uid: list[int]) -> None:
    caller_uid[0] = os.getuid() + 1
    with tempfile.TemporaryDirectory(prefix="secret-writer-other-", dir="/tmp") as directory:
        root = Path(directory)
        root.chmod(0o755)
        path = root / "writer.sock"
        received: list[bytes] = []
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener:
            listener.bind(str(path))
            listener.listen(1)
            listener.settimeout(5)

            def take_one() -> None:
                connection, _ = listener.accept()
                with connection:
                    connection.settimeout(1)
                    with contextlib.suppress(OSError):
                        received.append(connection.recv(65536))

            thread = threading.Thread(target=take_one, daemon=True)
            thread.start()
            with pytest.raises(SecretWriterError) as refused:
                SecretWriterClient(path, writer_uid=os.getuid()).put("claude", "jane.doe", "max", VALUE)
            thread.join(timeout=3)

    assert refused.value.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert b"".join(received) == b""


def test_a_socket_in_a_folder_others_may_write_is_not_used(writer: Writer) -> None:
    writer.socket.parent.chmod(0o777)

    with pytest.raises(SecretWriterError) as refused:
        writer.client.put("claude", "jane.doe", "max", VALUE)

    assert refused.value.status == HTTPStatus.SERVICE_UNAVAILABLE
    assert not writer.client.healthy()
    assert writer.google.requests == []


def test_the_service_imports_without_django() -> None:
    script = (
        "import sys\n"
        "import teatree.secret_writer.__main__\n"
        "loaded = sorted(name for name in sys.modules if name.partition('.')[0] == 'django')\n"
        "sys.exit(', '.join(loaded) or None)\n"
    )
    environment = {key: value for key, value in os.environ.items() if key != "DJANGO_SETTINGS_MODULE"}

    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, env=environment, check=False
    )

    assert (result.returncode, result.stderr) == (0, "")


@pytest.mark.parametrize("project", ["example-project", "example-shared"])
def test_the_writer_stores_into_the_venue_project_and_fetch_secret_reads_it_back_from_there(
    monkeypatch: pytest.MonkeyPatch, project: str
) -> None:
    monkeypatch.setenv(GCP_PROJECT_SETTING, project)
    monkeypatch.setenv(PROJECTS_SETTING, "example-project,example-shared")
    monkeypatch.setenv(REPLICA_LOCATION_SETTING, "region-1")
    google = Google()
    store = SecretManagerStore.impersonating(google_writer_account())
    with (
        patch("teatree.google_tokens.issuer.ImpersonatedTokenSource.read", Tokens().read),
        patch("httpx.HTTPTransport.handle_request", lambda _transport, request: google(request)),
        patch(
            "teatree.forge_writer.secret_fetch.run_bounded_group",
            side_effect=lambda command, **_: subprocess.CompletedProcess(command, 0, VALUE, ""),
        ) as gcloud,
    ):
        assert store.add(CONTAINER, VALUE) == "7"
        assert fetch_secret(CONTAINER) == VALUE

    assert str(google.requests[0].url).startswith(
        f"https://secretmanager.googleapis.com/v1/projects/{project}/secrets?"
    )
    assert f"--project={project}" in gcloud.call_args.args[0]


def test_the_writer_refuses_a_service_account_outside_the_factory_projects(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PROJECTS_SETTING, "example-project")

    with pytest.raises(ValueError, match="service account"):
        SecretManagerStore.impersonating("writer@elsewhere-1.iam.gserviceaccount.com")


def test_the_writer_names_no_region_of_its_own(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PROJECTS_SETTING, "example-project")
    monkeypatch.delenv(REPLICA_LOCATION_SETTING, raising=False)

    with pytest.raises(ValueError, match=REPLICA_LOCATION_SETTING):
        SecretManagerStore.impersonating("writer@example-project.iam.gserviceaccount.com")
