"""One-click connect of a person's own token: the consent page, then the one-time code turned into a token."""

import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import TypedDict
from urllib.parse import urlencode

import httpx
from django.views.decorators.debug import sensitive_variables

from teatree.backends.slack.endpoint import SLACK_API_URL
from teatree.backends.slack.scopes import PERSONAL_USER_SCOPES
from teatree.outlook import outlook
from teatree.secret_store import secret_registry
from teatree.user_secrets import token_check
from teatree.utils.secrets import SecretNotFoundError, SecretStoreError, read_pass_required

PENDING_KEY = "user_secret_connect"
SLACK = "Slack"
MICROSOFT = "Microsoft"
_PENDING_SECONDS = 600


class ConnectError(RuntimeError):
    pass


class PendingConnect(TypedDict):
    kind: str
    state: str
    operator: int
    expires: float


@dataclass(frozen=True, slots=True)
class AppCredentials:
    client_id: str
    client_secret: str
    tenant_id: str = ""


@dataclass(frozen=True, slots=True)
class Connector:
    kind: str
    title: str
    app: Callable[[], AppCredentials]
    authorize: Callable[[AppCredentials, str, str], str]
    exchange: Callable[[AppCredentials, str, str], str]


@sensitive_variables("app", "body")
def _slack_exchange(app: AppCredentials, code: str, redirect_uri: str) -> str:
    form = {"client_id": app.client_id, "client_secret": app.client_secret, "code": code, "redirect_uri": redirect_uri}
    try:
        with token_check.http_client() as client:
            body = client.post(f"{SLACK_API_URL}/oauth.v2.access", data=form).json()
    except (httpx.HTTPError, ValueError) as exc:
        msg = f"could not ask Slack ({type(exc).__name__})"
        raise ConnectError(msg) from None
    user = body.get("authed_user") if isinstance(body, dict) and body.get("ok") else None
    token = user.get("access_token") if isinstance(user, dict) else None
    if not isinstance(token, str) or not token:
        error = body.get("error", "no user token in the answer") if isinstance(body, dict) else "no answer"
        raise ConnectError(str(error))
    return token


def _slack_app() -> AppCredentials:
    return AppCredentials(
        _read(secret_registry.SLACK_CONNECT_CLIENT_ID.label, SLACK),
        _read(secret_registry.SLACK_CONNECT_CLIENT_SECRET.label, SLACK),
    )


def _slack_authorize(app: AppCredentials, redirect_uri: str, state: str) -> str:
    params = {
        "client_id": app.client_id,
        "user_scope": ",".join(PERSONAL_USER_SCOPES),
        "redirect_uri": redirect_uri,
        "state": state,
    }
    return f"https://slack.com/oauth/v2/authorize?{urlencode(params)}"


def _microsoft_app() -> AppCredentials:
    try:
        registration = outlook.load_credentials()
    except outlook.OutlookCredentialsError as exc:
        msg = f"Connect {MICROSOFT} is not set up on this factory yet: {exc}"
        raise ConnectError(msg) from None
    return AppCredentials(registration.client_id, registration.client_secret, registration.tenant_id)


def _microsoft_registration(app: AppCredentials) -> outlook.OutlookCredentials:
    return outlook.OutlookCredentials(app.tenant_id, app.client_id, app.client_secret)


def _microsoft_authorize(app: AppCredentials, redirect_uri: str, state: str) -> str:
    return outlook.authorize_url(_microsoft_registration(app), redirect_uri=redirect_uri, state=state)


@sensitive_variables("app")
def _microsoft_exchange(app: AppCredentials, code: str, redirect_uri: str) -> str:
    try:
        return outlook.redeem_code(_microsoft_registration(app), code, redirect_uri=redirect_uri)
    except outlook.OutlookReadError as exc:
        raise ConnectError(str(exc)) from None


CONNECTORS = {
    connector.kind: connector
    for connector in (
        Connector("slack", SLACK, _slack_app, _slack_authorize, _slack_exchange),
        Connector("microsoft", MICROSOFT, _microsoft_app, _microsoft_authorize, _microsoft_exchange),
    )
}


def connector_for(kind: str) -> Connector | None:
    return CONNECTORS.get(kind)


def _read(name: str, title: str) -> str:
    try:
        return read_pass_required(name)
    except (SecretNotFoundError, SecretStoreError):
        msg = f"Connect {title} is not set up on this factory yet: paste a token below instead"
        raise ConnectError(msg) from None


def authorize(connector: Connector, *, operator_pk: int, redirect_uri: str) -> tuple[str, PendingConnect]:
    """The consent page to send the person to, and the pending answer the session keeps for the callback."""
    state = secrets.token_urlsafe(32)
    pending: PendingConnect = {
        "kind": connector.kind,
        "state": state,
        "operator": operator_pk,
        "expires": time.time() + _PENDING_SECONDS,
    }
    return connector.authorize(connector.app(), redirect_uri, state), pending


def accepts(pending: object, connector: Connector, *, operator_pk: int, state: str) -> bool:
    if not isinstance(pending, dict) or not state:
        return False
    return (
        pending.get("kind") == connector.kind
        and pending.get("operator") == operator_pk
        and float(pending.get("expires", 0)) > time.time()
        and secrets.compare_digest(str(pending.get("state", "")), state)
    )


@sensitive_variables("app")
def exchange(connector: Connector, code: str, redirect_uri: str) -> str:
    return connector.exchange(connector.app(), code, redirect_uri)
