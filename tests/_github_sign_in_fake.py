"""GitHub as a sign-in meets it: the pages a person's browser is sent to, and the API behind them over HTTP.

The browser's half is methods that return the address GitHub sends the browser back to; the API's half answers real
``httpx`` requests in memory. It checks what GitHub checks: the client's secret, the registered callback, a code used
once and its PKCE verifier. Accounts, apps and tokens are invented.
"""

import base64
import hashlib
import html
import itertools
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from unittest.mock import patch
from urllib.parse import parse_qs, parse_qsl, urlencode, urlsplit

import httpx
from django.test import Client, override_settings

from teatree.utils.forge_http import ForgeConnections, ForgeSession

_UNREACHABLE_HOSTS = frozenset({"localhost", "127.0.0.1", "[::1]"})
_NAME_LIMIT = 34
HOST = "factory.example"
CONNECT_PAGE = "/dash/settings/github/"
#: The one form of the Connect GitHub page that leaves the instance.
GITHUB_FORM = re.compile(
    r'<form method="post" action="([^"]+)">\s*<input type="hidden" name="manifest" value="([^"]+)">'
)
BEHIND_A_PROXY = override_settings(
    ALLOWED_HOSTS=[HOST], SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"), SESSION_COOKIE_SECURE=True
)


@dataclass
class Browser:
    """A browser at the instance's https address; the proxy in front passes plain http on, with its two headers."""

    client: Client
    host: str = HOST
    forwarded_proto: str = "https"

    def get(self, address: str) -> object:
        parts = urlsplit(address)
        path = f"{parts.path}?{parts.query}" if parts.query else parts.path
        headers = {"host": self.host, "x-forwarded-proto": self.forwarded_proto}
        return self.client.get(path, headers=headers)

    def page(self) -> str:
        return self.get(CONNECT_PAGE).content.decode()

    def form(self) -> tuple[str, str]:
        found = GITHUB_FORM.search(self.page())
        assert found is not None, "the page has no form that goes to GitHub"
        action, manifest = found.groups()
        return html.unescape(action), html.unescape(manifest)


@dataclass(frozen=True, slots=True)
class Account:
    login: str
    id: int
    type: str = "User"


@dataclass(frozen=True, slots=True)
class App:
    client_id: str
    client_secret: str
    callback_urls: tuple[str, ...]
    manifest: dict[str, object] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Authorization:
    app: App
    account: Account
    challenge: str
    redirect_uri: str


@dataclass
class SignInGitHub:
    apps: dict[str, App] = field(default_factory=dict)
    requests: list[httpx.Request] = field(default_factory=list)
    #: Set to make the API answer nothing but this status.
    outage: int = 0
    _codes: dict[str, _Authorization] = field(default_factory=dict)
    _new_apps: dict[str, tuple[App, Account]] = field(default_factory=dict)
    _tokens: dict[str, Account] = field(default_factory=dict)
    _numbers: Iterator[int] = field(default_factory=itertools.count)

    def register(self, client_id: str, client_secret: str, callback_url: str) -> App:
        app = self.apps[client_id] = App(client_id, client_secret, (callback_url,))
        return app

    def authorize(self, location: str, account: Account) -> str:
        """*account* agrees on the authorize page at *location*."""
        page = urlsplit(location)
        assert f"{page.scheme}://{page.netloc}{page.path}" == "https://github.com/login/oauth/authorize"
        asked = dict(parse_qsl(page.query))
        app = self.apps[asked["client_id"]]
        assert asked["redirect_uri"] in app.callback_urls
        assert asked["code_challenge_method"] == "S256"
        code = f"code-{next(self._numbers)}"
        self._codes[code] = _Authorization(app, account, asked["code_challenge"], asked["redirect_uri"])
        return f"{asked['redirect_uri']}?{urlencode({'code': code, 'state': asked['state']})}"

    def confirm_app(self, action: str, manifest: str, account: Account) -> str:
        """*account* confirms the app the form at *action* brought, once GitHub found nothing wrong with its manifest."""
        page = urlsplit(action)
        assert f"{page.scheme}://{page.netloc}{page.path}" == "https://github.com/settings/apps/new"
        wanted = json.loads(manifest)
        hook = wanted.get("hook_attributes", {}).get("url", "")
        assert hook, "Hook url cannot be blank"
        assert urlsplit(hook).hostname not in _UNREACHABLE_HOSTS, "Hook url is not reachable over the public Internet"
        assert len(wanted["name"]) <= _NAME_LIMIT
        number = next(self._numbers)
        app = App(f"Iv-{number}", f"app-secret-{number}", tuple(wanted["callback_urls"]), wanted)
        self._new_apps[f"new-app-{number}"] = (app, account)
        query = {"code": f"new-app-{number}", **dict(parse_qsl(page.query))}
        return f"{wanted['redirect_url']}?{urlencode(query)}"

    @contextmanager
    def serving(self) -> Iterator["SignInGitHub"]:
        client = httpx.Client(transport=httpx.MockTransport(self._handle))
        session = ForgeSession(ForgeConnections(max_connections=1, sleep=lambda _seconds: None), client)
        with (
            patch("teatree.core.operator_auth.operator_oauth.client_for_url", return_value=session),
            patch("teatree.core.operator_auth.github_app_setup.client_for_url", return_value=session),
        ):
            yield self

    def _handle(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.outage:
            return httpx.Response(self.outage, json={"message": "try later"})
        match request.method, f"{request.url.scheme}://{request.url.host}{request.url.path}":
            case "POST", "https://github.com/login/oauth/access_token":
                return self._token({key: values[0] for key, values in parse_qs(request.content.decode()).items()})
            case "GET", "https://api.github.com/user":
                return self._user(request.headers.get("Authorization", "").removeprefix("Bearer "))
            case "POST", address if address.startswith("https://api.github.com/app-manifests/"):
                return self._conversion(request.url.path.split("/")[2])
        return httpx.Response(404, json={"message": "Not Found"})

    def _token(self, sent: dict[str, str]) -> httpx.Response:
        granted = self._codes.pop(sent["code"], None)
        if granted is None:
            return httpx.Response(200, json={"error": "bad_verification_code"})
        if (sent["client_id"], sent["client_secret"]) != (granted.app.client_id, granted.app.client_secret):
            return httpx.Response(200, json={"error": "incorrect_client_credentials"})
        digest = hashlib.sha256(sent["code_verifier"].encode()).digest()
        assert base64.urlsafe_b64encode(digest).rstrip(b"=").decode() == granted.challenge
        assert sent["redirect_uri"] == granted.redirect_uri
        token = f"user-token-{len(self._tokens)}"
        self._tokens[token] = granted.account
        return httpx.Response(200, json={"access_token": token, "token_type": "bearer", "scope": ""})

    def _user(self, token: str) -> httpx.Response:
        if (account := self._tokens.get(token)) is None:
            return httpx.Response(401, json={"message": "Bad credentials"})
        return httpx.Response(200, json={"id": account.id, "login": account.login, "type": account.type})

    def _conversion(self, code: str) -> httpx.Response:
        if (made := self._new_apps.pop(code, None)) is None:
            return httpx.Response(404, json={"message": "Not Found"})
        app, account = made
        self.apps[app.client_id] = app
        answer = {
            "id": 7,
            "client_id": app.client_id,
            "client_secret": app.client_secret,
            "webhook_secret": "app-webhook-secret",
            "pem": "app-private-key",
            "owner": {"id": account.id, "login": account.login, "type": account.type},
        }
        return httpx.Response(201, json=answer)
