import datetime as dt
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated

import httpx
from pydantic import AwareDatetime, BaseModel, ConfigDict, SecretStr, ValidationError, field_validator

from teatree.backends.pubsub import PubsubTokenUnavailableError, PubsubTokenUnreachableError
from teatree.google_tokens.leases import TokenLease, TokenUnavailableError

MAX_REPLY_BYTES = 16_384
GITLAB_EVENTS_ROUTE = "/tokens/gitlab-events"
GITLAB_EVENTS_SOCKET = Path("/run/token-broker/gitlab-events.sock")
FACTORY_LOGS_ROUTE = "/tokens/factory-logs"


class BrokerUnreachableError(TokenUnavailableError):
    pass


def _is_unreachable(failure: httpx.HTTPError) -> bool:
    return isinstance(failure, httpx.TransportError) or (
        isinstance(failure, httpx.HTTPStatusError) and failure.response.is_server_error
    )


class BrokerReply(BaseModel):
    model_config = ConfigDict(extra="forbid")

    access_token: SecretStr
    expires_at: Annotated[dt.datetime, AwareDatetime]

    @field_validator("access_token")
    @classmethod
    def usable_token(cls, value: SecretStr) -> SecretStr:
        token = value.get_secret_value()
        if not token or any(character.isspace() for character in token):
            message = "the token must be nonempty and contain no whitespace"
            raise ValueError(message)
        return value


def lease_from_reply(body: bytes) -> TokenLease:
    try:
        reply = BrokerReply.model_validate_json(body)
    except ValidationError:
        message = "the token broker returned an invalid lease"
        raise TokenUnavailableError(message) from None
    return TokenLease(reply.access_token.get_secret_value(), reply.expires_at)


@dataclass(frozen=True, slots=True)
class UnixTokenSource:
    socket_path: Path
    route: str = GITLAB_EVENTS_ROUTE

    def read(self) -> TokenLease:
        try:
            transport = httpx.HTTPTransport(uds=str(self.socket_path))
            with (
                httpx.Client(
                    transport=transport, base_url="http://token-broker", trust_env=False, timeout=20
                ) as client,
                client.stream("GET", self.route) as response,
            ):
                response.raise_for_status()
                body = bytearray()
                for chunk in response.iter_bytes():
                    body.extend(chunk)
                    if len(body) > MAX_REPLY_BYTES:
                        message = "the token broker returned an oversized lease"
                        raise TokenUnavailableError(message)
                return lease_from_reply(bytes(body))
        except httpx.HTTPError as failure:
            message = "the token broker is unavailable"
            raise (BrokerUnreachableError if _is_unreachable(failure) else TokenUnavailableError)(message) from None


@dataclass(frozen=True, slots=True)
class GitLabEventsTokenSource:
    socket_path: Path

    def read(self) -> str:
        try:
            return UnixTokenSource(self.socket_path, GITLAB_EVENTS_ROUTE).read().access_token
        except BrokerUnreachableError as down:
            raise PubsubTokenUnreachableError(str(down)) from None
        except TokenUnavailableError as refused:
            raise PubsubTokenUnavailableError(str(refused)) from None


@dataclass(frozen=True, slots=True)
class FactoryLogsTokenSource:
    socket_path: Path

    def read(self) -> str:
        return UnixTokenSource(self.socket_path, FACTORY_LOGS_ROUTE).read().access_token
