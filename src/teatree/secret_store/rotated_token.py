"""A service that refuses a rotated token is asked again with the current one, once."""

import logging
from collections.abc import Generator

import httpx

from teatree.backends.slack.bot_errors import GLOBAL_TOKEN_FAILURES
from teatree.secret_store.secret_manager import MountedSecretStore
from teatree.types import ScannerErrorClass
from teatree.utils.secrets import SecretStoreError

logger = logging.getLogger(__name__)

_SLACK_HOST = "slack.com"


def refused(response: httpx.Response) -> bool:
    """Whether the service refused the token: HTTP 401, or Slack's ``ok:false`` with an authentication error."""
    if response.status_code == httpx.codes.UNAUTHORIZED:
        return True
    if response.status_code != httpx.codes.OK or response.request.url.host != _SLACK_HOST:
        return False
    try:
        body = response.json()
    except ValueError:
        return False
    return isinstance(body, dict) and GLOBAL_TOKEN_FAILURES.get(str(body.get("error"))) is ScannerErrorClass.AUTH


def replacement_for(rejected: str) -> str | None:
    try:
        return MountedSecretStore.replacement_for(rejected)
    except SecretStoreError:
        logger.warning(
            "A service refused a Secret Manager token and Secret Manager could not replace it", exc_info=True
        )
        return None


class RotatedTokenAuth(httpx.Auth):
    """Sends the request again with the replacement when its bearer token is refused and Secret Manager has one.

    Only a token a Secret Manager name served is ever replaced, and only by that name's current value.
    """

    requires_response_body = True

    def __init__(self, token: str) -> None:
        self.token = token

    def auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response]:
        response = yield request
        if refused(response) and (replacement := replacement_for(self.token)):
            request.headers["Authorization"] = f"Bearer {replacement}"
            yield request
