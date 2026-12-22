"""The worker's side of the forge writer: a product write goes over a unix socket and holds no credential."""

import os
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict
from urllib.parse import quote

import httpx

from teatree.config.closed_projects import declarations_refusal
from teatree.core.send_proxy import OutboundBlockedError
from teatree.core.session_identity import current_session_id
from teatree.forge_writer.owner_request import MergeRecordRequest, OwnerRequest, Verb
from teatree.forge_writer.policy import UPLOAD_KIND, PolicyRefusalError, admit
from teatree.forge_writer.transport import may_have_gone_out
from teatree.forge_writer.upload import MediaUpload, RefusedUploadError, safe_file_name
from teatree.forge_writer.venue import writer_socket
from teatree.types import RawAPIDict
from teatree.utils.forge import GITHUB_API_URL, GITLAB_API_URL
from teatree.utils.forge_write_routes import Lane

_READ_TIMEOUT_SECONDS = 60.0
_UPLOAD_WAIT_SECONDS = 120.0
_REFUSED_STATUSES = frozenset({400, 403, 429, 503})
_HTTP_STATUS_CODES = range(100, 600)


class WriterHealth(TypedDict, total=False):
    readable: bool
    problem: str
    error_class: str
    account: str
    fingerprint: str
    scopes: list[str]
    projects: list[str]
    guard: str
    log: str
    limits: dict[str, int]
    owner_pool: RawAPIDict


class ForgeWriterUnavailableError(OutboundBlockedError):
    pass


class ForgeWriterNoAnswerError(ForgeWriterUnavailableError, httpx.TransportError):
    """The writer may have sent the write, but its outcome is unknown."""

    def __init__(self, reason: str) -> None:
        httpx.TransportError.__init__(self, reason)


class ForgeWriterRefusedError(OutboundBlockedError, httpx.HTTPError):
    def __init__(self, reason: str, *, status: int | None = None) -> None:
        httpx.HTTPError.__init__(self, reason)
        self.status = status


@dataclass(frozen=True, slots=True)
class ForgeWriterRelay:
    socket_path: str

    @classmethod
    def for_venue(cls) -> "ForgeWriterRelay | None":
        socket_path = writer_socket()
        return cls(socket_path) if socket_path else None

    def send(self, method: str, endpoint: str, payload: object = None, *, stated_reason: str = "") -> httpx.Response:
        try:
            admitted = admit(method, endpoint, allow_user=True, allow_app=True)
        except PolicyRefusalError as exc:
            raise ForgeWriterRefusedError(str(exc)) from exc
        if admitted.kind == UPLOAD_KIND:
            msg = "an upload goes to the writer's upload route, which takes an image or a short clip and nothing else"
            raise ForgeWriterRefusedError(msg)
        run_id = current_session_id() or f"pid-{os.getpid()}"
        body = {"method": method, "endpoint": endpoint, "payload": payload, "run": run_id}
        relayed = self._post({**body, "stated_reason": stated_reason} if stated_reason else body)
        api = GITHUB_API_URL if admitted.lane == Lane.APP else GITLAB_API_URL
        return self._as_response(relayed, method, endpoint, api=api)

    def upload(self, project: str, file_name: str, content: bytes) -> httpx.Response:
        endpoint = f"projects/{project}/uploads"
        try:
            admit("POST", endpoint)
            media = MediaUpload(project, file_name, content)
        except (PolicyRefusalError, RefusedUploadError) as exc:
            raise ForgeWriterRefusedError(str(exc)) from exc
        run_id = current_session_id() or f"pid-{os.getpid()}"
        relayed = self._request(
            "POST", "/v1/upload", json={**media.as_body(), "run": run_id}, timeout=_UPLOAD_WAIT_SECONDS
        )
        return self._as_response(relayed, "POST", endpoint)

    def upload_file(self, project: str, source: Path) -> httpx.Response:
        try:
            content = source.read_bytes()
        except OSError as exc:
            msg = f"{source.name} cannot be read ({type(exc).__name__})"
            raise ForgeWriterRefusedError(msg) from exc
        return self.upload(project, safe_file_name(source.name), content)

    def owner_verb(self, request: OwnerRequest) -> httpx.Response:
        if reason := declarations_refusal():
            raise ForgeWriterRefusedError(reason)
        run_id = request.run or current_session_id() or f"pid-{os.getpid()}"
        body = {**request.as_body(), "run": run_id}
        relayed = self._request("POST", f"/v1/{request.verb.value}", json=body)
        method = "PUT" if request.verb is Verb.MERGE else "POST"
        tail = "notes" if request.verb is Verb.NOTE else request.verb.value
        endpoint = f"projects/{quote(request.project, safe='')}/merge_requests/{request.iid}/{tail}"
        return self._as_response(relayed, method, endpoint)

    def record_hand_merge(self, *, project: str, iid: int, merged_sha: str, recorded_by: str, run: str = "") -> bool:
        """Whether the writer entered a new row for a merge done by hand; a refusal or an unreachable writer raises."""
        run_id = run or current_session_id() or f"pid-{os.getpid()}"
        request = MergeRecordRequest(project, iid, merged_sha, recorded_by, run_id)
        relayed = self._request("POST", "/v1/merge-record", json=request.as_body())
        answer = self._answer_of(relayed)
        if relayed.status_code in _REFUSED_STATUSES:
            raise ForgeWriterRefusedError(str(answer.get("refused", "the writer refused")))
        if relayed.status_code != httpx.codes.OK:
            msg = f"the forge writer answered {relayed.status_code} to the merge record"
            raise ForgeWriterUnavailableError(msg)
        return answer["recorded"] is True

    def _as_response(
        self, relayed: httpx.Response, method: str, endpoint: str, *, api: str = GITLAB_API_URL
    ) -> httpx.Response:
        answer = self._answer_of(relayed)
        request = httpx.Request(method.upper(), f"{api}/{endpoint.removeprefix('/')}")
        if relayed.status_code in _REFUSED_STATUSES:
            raise ForgeWriterRefusedError(str(answer.get("refused", "the writer refused")), status=relayed.status_code)
        if relayed.status_code != httpx.codes.OK:
            return httpx.Response(relayed.status_code, json=answer, request=request)
        if type(status := answer.get("status")) is not int or status not in _HTTP_STATUS_CODES or "body" not in answer:
            msg = "the forge writer's acknowledgment needs a valid HTTP status and a body field"
            raise ForgeWriterNoAnswerError(msg)
        return httpx.Response(status, json=answer["body"], request=request)

    def log_latest(self, limit: int = 20) -> list[dict[str, object]]:
        response = self._request("GET", "/v1/log", params={"limit": limit})
        response.raise_for_status()
        return response.json()["entries"]

    def health(self) -> WriterHealth:
        response = self._request("GET", "/v1/health")
        response.raise_for_status()
        return response.json()

    @staticmethod
    def _answer_of(relayed: httpx.Response) -> dict[str, object]:
        try:
            answer = relayed.json()
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            msg = f"the forge writer answered {relayed.status_code} with something that is not a JSON object"
            raise ForgeWriterNoAnswerError(msg)
        return answer

    def _post(self, body: dict[str, object]) -> httpx.Response:
        return self._request("POST", "/v1/write", json=body)

    def _request(
        self,
        method: str,
        path: str,
        *,
        timeout: float = _READ_TIMEOUT_SECONDS,
        json: object = None,
        params: Mapping[str, int] | None = None,
    ) -> httpx.Response:
        if not Path(self.socket_path).exists():
            msg = f"the forge writer's socket {self.socket_path} is absent"
            raise ForgeWriterUnavailableError(msg)
        transport = httpx.HTTPTransport(uds=self.socket_path)
        try:
            with httpx.Client(transport=transport, base_url="http://forge-writer", timeout=timeout) as client:
                return client.request(method, path, json=json, params=params)
        except httpx.TransportError as exc:
            if may_have_gone_out(exc):
                msg = f"the forge writer at {self.socket_path} gave no answer ({type(exc).__name__})"
                raise ForgeWriterNoAnswerError(msg) from exc
            msg = f"the forge writer at {self.socket_path} cannot be reached ({type(exc).__name__})"
            raise ForgeWriterUnavailableError(msg) from exc
