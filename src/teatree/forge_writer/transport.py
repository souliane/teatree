"""The writer's call to its pinned forge URL under the admitted lane's token."""

from dataclasses import dataclass
from http import HTTPStatus
from typing import Protocol, runtime_checkable
from urllib.parse import unquote

import httpx

from teatree.core.send_proxy import OutboundBlockedError
from teatree.forge_client.pool import api as pooled_http
from teatree.forge_identity.introspect import api_get
from teatree.forge_writer.policy import Admitted
from teatree.forge_writer.upload import MediaUpload
from teatree.utils.forge import auth_headers
from teatree.utils.gitlab_project_path import read_project_path

# connect + write + read stay far under the relay's wait, so no write lands after its caller gave up
_TIMEOUT = httpx.Timeout(connect=4.0, write=4.0, read=17.0, pool=5.0)
# a clip is up to 10 MiB, so the waits are longer than a comment's; the relay's upload wait stays above their sum
UPLOAD_TIMEOUT = httpx.Timeout(connect=4.0, write=30.0, read=30.0, pool=5.0)
_NEVER_SENT = (httpx.ConnectError, httpx.ConnectTimeout)


class TokenSource(Protocol):
    def token_for(self, project_ref: str) -> str: ...

    def path_for(self, project_ref: str) -> str: ...

    def refresh_soon(self) -> None: ...


@runtime_checkable
class NamesItsRefusals(Protocol):
    def refusal_reason(self, project_ref: str) -> str: ...


class NoWriteTokenError(LookupError):
    pass


def may_have_gone_out(failure: Exception) -> bool:
    # A refused send never left, unless the refusal is itself a lost answer (the relay's no-answer error).
    refused = isinstance(failure, OutboundBlockedError) and not isinstance(failure, httpx.TransportError)
    return not (refused or isinstance(failure, (*_NEVER_SENT, NoWriteTokenError)))


@dataclass(frozen=True, slots=True)
class PinnedSender:
    api: str
    tokens: TokenSource
    forge: str = "gitlab"

    def project_path(self, admitted: Admitted, *, token: str) -> str:
        try:
            return read_project_path(
                unquote(admitted.project_ref), lambda endpoint: api_get(endpoint, token, api=self.api).json()
            )
        except (httpx.HTTPError, ValueError):
            return ""

    def send(
        self, admitted: Admitted, method: str, endpoint: str, payload: object, *, token: str = ""
    ) -> httpx.Response:
        response = self._once(method, endpoint, payload, token=token or self.require_token(admitted))
        if response.status_code == HTTPStatus.UNAUTHORIZED:
            self.tokens.refresh_soon()
        return response

    def upload(self, admitted: Admitted, media: MediaUpload, *, token: str) -> httpx.Response:
        response = pooled_http.request(
            "POST",
            f"{self.api}/projects/{admitted.project_ref}/uploads",
            headers={"PRIVATE-TOKEN": token},
            files={"file": (media.file_name, media.content, media.mime)},
            follow_redirects=False,
            timeout=UPLOAD_TIMEOUT,
        )
        if response.status_code == HTTPStatus.UNAUTHORIZED:
            self.tokens.refresh_soon()
        return response

    def require_token(self, admitted: Admitted) -> str:
        token = self.tokens.token_for(admitted.project_ref)
        if not token:
            msg = f"no write token for project {admitted.project_ref}"
            if isinstance(self.tokens, NamesItsRefusals) and (
                reason := self.tokens.refusal_reason(admitted.project_ref)
            ):
                msg = f"{msg}: {reason}"
            raise NoWriteTokenError(msg)
        return token

    def _once(self, method: str, endpoint: str, payload: object, *, token: str) -> httpx.Response:
        url = f"{self.api}/{endpoint.removeprefix('/')}"
        try:
            return self._call(method, url, token, payload)
        except _NEVER_SENT:
            if method.upper() == "POST":
                raise
        return self._call(method, url, token, payload)

    def _call(self, method: str, url: str, token: str, payload: object) -> httpx.Response:
        return pooled_http.request(
            method.upper(),
            url,
            headers=auth_headers(self.forge, token),
            json=payload,
            timeout=_TIMEOUT,
            follow_redirects=False,
        )
