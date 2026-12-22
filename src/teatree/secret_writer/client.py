import http.client
import json
from dataclasses import dataclass
from http import HTTPStatus
from pathlib import Path

from pydantic import BaseModel, ConfigDict, ValidationError

from teatree.deploy_layout import IMAGE_UID
from teatree.utils.peer_checked_socket import PeerSocketError, connect_checked

#: The volume the admin and the writer share is open to the pod, so the socket sits in a folder the writer makes.
SOCKET_VOLUME = Path("/run/factory-secret-writer")
DEFAULT_SOCKET = SOCKET_VOLUME / "socket" / "writer.sock"
PUT_ROUTE = "/v1/user-secret"
SET_UP_ROUTE = "/v1/set-up-secret"
SET_UP_CHECK_ROUTE = f"{SET_UP_ROUTE}/check"
HEALTH_ROUTE = "/v1/health"
MAX_BODY_BYTES = 16_384
SERVICE = "the secret writer"
TIMEOUT_SECONDS = 30.0


class SecretWriterError(RuntimeError):
    def __init__(self, message: str, *, status: int) -> None:
        super().__init__(message)
        self.status = status


@dataclass(frozen=True, slots=True)
class PutResult:
    secret: str
    version: str


class PutReply(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    secret: str
    version: str


class Refusal(BaseModel):
    error: str


@dataclass(frozen=True, slots=True)
class Reply:
    status: int
    body: bytes


class _CheckedConnection(http.client.HTTPConnection):
    """HTTP to the writer over a connection that exists only once the socket and its peer are the writer's."""

    def __init__(self, socket_path: Path, writer_uid: int) -> None:
        super().__init__("secret-writer", timeout=TIMEOUT_SECONDS)
        self.socket_path = socket_path
        self.writer_uid = writer_uid

    def connect(self) -> None:
        self.sock = connect_checked(
            self.socket_path, owner_uid=self.writer_uid, service=SERVICE, timeout=TIMEOUT_SECONDS
        )


@dataclass(frozen=True, slots=True)
class SecretWriterClient:
    socket_path: Path = DEFAULT_SOCKET
    writer_uid: int = IMAGE_UID

    def put(self, kind: str, handle: str, label: str | None, value: str) -> PutResult:
        return self._post(PUT_ROUTE, {"kind": kind, "handle": handle, "label": label, "value": value})

    def put_set_up(self, secret: str, value: str) -> PutResult:
        """Store what the dashboard's own set-up obtained; the writer takes only the ids a set-up may store."""
        return self._post(SET_UP_ROUTE, {"secret": secret, "value": value})

    def check_set_up(self, secret: str) -> None:
        """Raise what :meth:`put_set_up` would raise for *secret* now, before there is a value to lose."""
        self._post(SET_UP_CHECK_ROUTE, {"secret": secret})

    def _post(self, route: str, payload: dict[str, str | None]) -> PutResult:
        try:
            reply = self._request("POST", route, json.dumps(payload).encode())
        except PeerSocketError as refused:
            raise SecretWriterError(str(refused), status=HTTPStatus.SERVICE_UNAVAILABLE) from None
        except (OSError, http.client.HTTPException):
            message = "the secret writer is unavailable"
            raise SecretWriterError(message, status=HTTPStatus.SERVICE_UNAVAILABLE) from None
        if len(reply.body) > MAX_BODY_BYTES:
            message = "the secret writer returned an oversized reply"
            raise SecretWriterError(message, status=HTTPStatus.BAD_GATEWAY)
        if reply.status != HTTPStatus.OK:
            raise SecretWriterError(_refusal_text(reply), status=reply.status)
        try:
            put = PutReply.model_validate_json(reply.body)
        except ValidationError:
            message = "the secret writer returned an invalid reply"
            raise SecretWriterError(message, status=HTTPStatus.BAD_GATEWAY) from None
        return PutResult(put.secret, put.version)

    def healthy(self) -> bool:
        try:
            return self._request("GET", HEALTH_ROUTE, None).status == HTTPStatus.OK
        except (OSError, http.client.HTTPException):
            return False

    def _request(self, method: str, route: str, body: bytes | None) -> Reply:
        connection = _CheckedConnection(self.socket_path, self.writer_uid)
        try:
            headers = {"Content-Type": "application/json"} if body is not None else {}
            connection.request(method, route, body=body, headers=headers)
            response = connection.getresponse()
            return Reply(response.status, response.read(MAX_BODY_BYTES + 1))
        finally:
            connection.close()


def _refusal_text(reply: Reply) -> str:
    try:
        return Refusal.model_validate_json(reply.body).error
    except ValidationError:
        return f"the secret writer refused with HTTP {reply.status}"
