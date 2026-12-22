from http import HTTPStatus
from pathlib import Path
from typing import ClassVar, cast, override

from pydantic import BaseModel, ConfigDict, SecretStr, StrictStr, ValidationError, field_validator

from teatree.secret_store.secret_mounts import SET_UP_IDS
from teatree.secret_store.secret_registry import user_secret_id
from teatree.secret_store.secret_value import one_line_value
from teatree.secret_store.user_secret_ids import UserSecretIdError
from teatree.secret_writer.backends import SecretStore
from teatree.secret_writer.client import HEALTH_ROUTE, MAX_BODY_BYTES, PUT_ROUTE, SET_UP_CHECK_ROUTE, SET_UP_ROUTE
from teatree.secret_writer.store import StoreRefusalError
from teatree.utils.peer_checked_socket import JsonHandler, PeerCheckedUnixServer


class WriterRequest(BaseModel):
    """What one route is asked: the id it names, and what the store does with it."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    shape: ClassVar[str]

    def secret_id(self) -> str:
        raise NotImplementedError

    def carry_out(self, store: SecretStore, secret_id: str) -> str:
        """The version stored under *secret_id*; empty when nothing was."""
        raise NotImplementedError


class StoreRequest(WriterRequest):
    value: SecretStr

    @override
    def carry_out(self, store: SecretStore, secret_id: str) -> str:
        return store.add(secret_id, self.value.get_secret_value())

    @field_validator("value")
    @classmethod
    def one_line(cls, value: SecretStr) -> SecretStr:
        return SecretStr(one_line_value(value.get_secret_value()))


class PutRequest(StoreRequest):
    shape = "{kind, handle, label, value} with a one-line value"

    kind: StrictStr
    handle: StrictStr
    label: StrictStr | None

    @override
    def secret_id(self) -> str:
        return user_secret_id(self.kind, self.handle, self.label)


class SetUpCheck(WriterRequest):
    shape = "{secret}"

    secret: StrictStr

    @override
    def secret_id(self) -> str:
        if self.secret not in SET_UP_IDS:
            message = f"{self.secret!r} is not a secret a set-up stores"
            raise UserSecretIdError(message)
        return self.secret

    @override
    def carry_out(self, store: SecretStore, secret_id: str) -> str:
        store.check(secret_id)
        return ""


class SetUpRequest(StoreRequest, SetUpCheck):
    shape = "{secret, value} with a one-line value"


_REQUESTS: dict[str, type[WriterRequest]] = {
    PUT_ROUTE: PutRequest,
    SET_UP_ROUTE: SetUpRequest,
    SET_UP_CHECK_ROUTE: SetUpCheck,
}


class WriterHandler(JsonHandler):
    @override
    def do_GET(self) -> None:
        if self.path == HEALTH_ROUTE:
            self.reply(HTTPStatus.OK, {"status": "ok"})
            return
        super().do_GET()

    @override
    def do_POST(self) -> None:
        if (wanted := _REQUESTS.get(self.path)) is None:
            super().do_POST()
            return
        try:
            length = int(self.headers.get("Content-Length", ""))
        except ValueError:
            self.reply(HTTPStatus.LENGTH_REQUIRED, {"error": "the request needs a Content-Length"})
            return
        if not 0 <= length <= MAX_BODY_BYTES:
            self.close_connection = True
            self.reply(HTTPStatus.REQUEST_ENTITY_TOO_LARGE, {"error": f"the body exceeds {MAX_BODY_BYTES} bytes"})
            return
        try:
            request = wanted.model_validate_json(self.rfile.read(length))
        except ValidationError:
            self.reply(HTTPStatus.BAD_REQUEST, {"error": f"the body is not {wanted.shape}"})
            return
        try:
            secret_id = request.secret_id()
        except UserSecretIdError as refused:
            self.reply(HTTPStatus.BAD_REQUEST, {"error": str(refused)})
            return
        self._carry_out(request, secret_id)

    def _carry_out(self, request: WriterRequest, secret_id: str) -> None:
        store = cast("SecretWriterServer", self.server).store
        try:
            version = request.carry_out(store, secret_id)
        except StoreRefusalError as refused:
            self.reply(HTTPStatus(refused.status), {"error": str(refused)})
            return
        self.reply(HTTPStatus.OK, {"secret": secret_id, "version": version})


class SecretWriterServer(PeerCheckedUnixServer):
    service = "the secret writer"

    def __init__(self, path: Path, *, store: SecretStore, caller_uid: int) -> None:
        self.store = store
        super().__init__(path, WriterHandler, caller_uid=caller_uid)
