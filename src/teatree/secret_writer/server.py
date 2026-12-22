from http import HTTPStatus
from pathlib import Path
from typing import ClassVar, cast, override

from pydantic import BaseModel, ConfigDict, SecretStr, StrictStr, ValidationError, field_validator

from teatree.secret_store.secret_mounts import SET_UP_IDS
from teatree.secret_store.secret_registry import user_secret_id
from teatree.secret_store.secret_value import one_line_value
from teatree.secret_store.user_secret_ids import UserSecretIdError
from teatree.secret_writer.backends import SecretStore
from teatree.secret_writer.client import HEALTH_ROUTE, MAX_BODY_BYTES, PUT_ROUTE, SET_UP_ROUTE
from teatree.secret_writer.store import StoreRefusalError
from teatree.utils.peer_checked_socket import JsonHandler, PeerCheckedUnixServer


class StoreRequest(BaseModel):
    """One value to store, under the id its route's request names."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    shape: ClassVar[str]

    value: SecretStr

    def secret_id(self) -> str:
        raise NotImplementedError

    @field_validator("value")
    @classmethod
    def one_line(cls, value: SecretStr) -> SecretStr:
        return SecretStr(one_line_value(value.get_secret_value()))


class PutRequest(StoreRequest):
    shape = "kind, handle, label, value"

    kind: StrictStr
    handle: StrictStr
    label: StrictStr | None

    @override
    def secret_id(self) -> str:
        return user_secret_id(self.kind, self.handle, self.label)


class SetUpRequest(StoreRequest):
    shape = "secret, value"

    secret: StrictStr

    @override
    def secret_id(self) -> str:
        if self.secret not in SET_UP_IDS:
            message = f"{self.secret!r} is not a secret a set-up stores"
            raise UserSecretIdError(message)
        return self.secret


_REQUESTS: dict[str, type[StoreRequest]] = {PUT_ROUTE: PutRequest, SET_UP_ROUTE: SetUpRequest}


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
            refusal = f"the body is not {{{wanted.shape}}} with a one-line value"
            self.reply(HTTPStatus.BAD_REQUEST, {"error": refusal})
            return
        try:
            secret_id = request.secret_id()
        except UserSecretIdError as refused:
            self.reply(HTTPStatus.BAD_REQUEST, {"error": str(refused)})
            return
        self._store(secret_id, request.value.get_secret_value())

    def _store(self, secret_id: str, value: str) -> None:
        store = cast("SecretWriterServer", self.server).store
        try:
            version = store.add(secret_id, value)
        except StoreRefusalError as refused:
            self.reply(HTTPStatus(refused.status), {"error": str(refused)})
            return
        self.reply(HTTPStatus.OK, {"secret": secret_id, "version": version})


class SecretWriterServer(PeerCheckedUnixServer):
    service = "the secret writer"

    def __init__(self, path: Path, *, store: SecretStore, caller_uid: int) -> None:
        self.store = store
        super().__init__(path, WriterHandler, caller_uid=caller_uid)
