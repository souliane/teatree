"""Connects GitHub sign-in: this instance registers an app of its own on GitHub, through GitHub's app manifest flow.

An admin's browser takes the manifest to GitHub; they confirm the app there and come back with a code, which is
exchanged once for the app's client id and secret. Only the browser comes back, so the address may be a private one.
The app asks for no permission. Its private key and webhook secret come with the same answer and are dropped.
"""

import json
import secrets
import time
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Self, TypedDict, cast
from urllib.parse import quote, urlencode

import httpx
from django.core.exceptions import ValidationError
from django.db import transaction
from django.db.models import Q
from django.urls import reverse
from django.views.decorators.debug import sensitive_variables

from teatree.backends.forge_pool import client_for_url
from teatree.config.operator_oauth_apps import GITHUB_SIGN_IN_ENTRY, parse_operator_oauth_apps, sign_in_callback_path
from teatree.core.models import OperatorIdentity
from teatree.core.operator_auth.landing import DASHBOARD_ROUTES
from teatree.core.operator_auth.sign_in_forges import configured_apps, sign_in_origin
from teatree.core.settings.global_write import set_global
from teatree.utils.forge import FORGE_HOSTS, GITHUB_API_URL
from teatree.utils.secrets import SecretStoreError, secret_write_refusal, write_pass

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser
    from django.http import HttpRequest

_FORGE = "github"
_WEB = f"https://{FORGE_HOSTS[_FORGE]}"
#: Where GitHub lists a person's own apps: an app a set-up could not finish with is deleted there.
APPS_PAGE = f"{_WEB}/settings/apps"
RETURN_ROUTE = "dash:connect_github_done"
_PENDING = "github_app_set_up"
#: GitHub's own limit for the whole flow.
_LIFETIME_SECONDS = 3600
_TIMEOUT_SECONDS = 10.0
#: GitHub wants a public webhook address even for a webhook that is off; this name never resolves (RFC 6761).
_NO_WEBHOOK_URL = "https://webhook.invalid/"
_START_OVER = f"Delete it at {APPS_PAGE} and press Connect GitHub again."


class _Webhook(TypedDict):
    url: str
    active: bool


class _Manifest(TypedDict):
    name: str
    description: str
    url: str
    redirect_url: str
    callback_urls: list[str]
    public: bool
    default_permissions: dict[str, str]
    default_events: list[str]
    request_oauth_on_install: bool
    hook_attributes: _Webhook


class _Pending(TypedDict):
    state: str
    origin: str
    admin: str
    expires: float


class GitHubSetUpError(RuntimeError):
    """Why GitHub was not connected, as a sentence for the admin who pressed the button."""


@dataclass(frozen=True, slots=True)
class GitHubSetUp:
    origin: str
    problem: str
    #: Where people sign in with GitHub now; empty while it is not connected.
    connected_at: str
    action: str = ""
    manifest: str = ""


@dataclass(frozen=True, slots=True)
class _Owner:
    external_id: str
    login: str
    is_person: bool


@dataclass(frozen=True, slots=True)
class _NewApp:
    client_id: str
    client_secret: str = field(repr=False)
    owner: _Owner

    @classmethod
    @sensitive_variables("answer")
    def redeem(cls, code: str) -> Self:
        """The app GitHub made, for the one-use *code* the browser brought back."""
        url = f"{GITHUB_API_URL}/app-manifests/{quote(code, safe='')}/conversions"
        try:
            response = client_for_url(url).request(
                "POST", url, payload=None, headers={"Accept": "application/vnd.github+json"}, timeout=_TIMEOUT_SECONDS
            )
            response.raise_for_status()
            answer = response.json()
            owner = answer["owner"]
            return cls(
                client_id=str(answer["client_id"]),
                client_secret=str(answer["client_secret"]),
                owner=_Owner(str(owner["id"]), str(owner["login"]), is_person=owner.get("type") == "User"),
            )
        except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError) as exc:
            message = f"GitHub did not hand the app over ({type(exc).__name__}). {_START_OVER}"
            raise GitHubSetUpError(message) from None

    def keep(self, origin: str) -> None:
        """The secret first: the sign-in page offers GitHub only once its app can be used."""
        try:
            apps = _with_this_app(origin, self.client_id)
            if not write_pass(GITHUB_SIGN_IN_ENTRY, self.client_secret):
                raise SecretStoreError.not_written(GITHUB_SIGN_IN_ENTRY)
            set_global("operator_oauth_apps", apps)
        except (SecretStoreError, ValidationError, ValueError, TypeError) as exc:
            message = f"GitHub made the app, but it could not be stored here: {exc}. {_START_OVER}"
            raise GitHubSetUpError(message) from None


def _sign_in_app(origin: str, client_id: str) -> dict[str, str]:
    return {
        "client_id": client_id,
        "client_secret_pass_key": GITHUB_SIGN_IN_ENTRY,
        "redirect_uri": f"{origin}{sign_in_callback_path(_FORGE)}",
    }


def _with_this_app(origin: str, client_id: str) -> dict[str, dict[str, str]]:
    raw = configured_apps()
    return parse_operator_oauth_apps(
        {**(raw if isinstance(raw, dict) else {}), _FORGE: _sign_in_app(origin, client_id)}
    )


def _problem(origin: str) -> str:
    """Why this page cannot connect GitHub from *origin*, asked before GitHub makes an app; empty when it can."""
    try:
        parse_operator_oauth_apps({_FORGE: _sign_in_app(origin, "asked-first")})
    except ValueError:
        return (
            f"This page was opened at {origin}, and GitHub sign-in needs https. "
            "Open it at the instance's https address."
            " If you did, the proxy in front ends https: set FACTORY_TRUST_FORWARDED_PROTO=1 and restart."
        )
    try:
        _with_this_app(origin, "asked-first")
    except (ValueError, TypeError):
        return "The setting operator_oauth_apps holds something teatree cannot read. Correct it in Settings first."
    if refusal := secret_write_refusal(GITHUB_SIGN_IN_ENTRY):
        return (
            f"This instance cannot store the app's secret, so nothing is made on GitHub yet: {refusal}."
            " Run the installer again, then reload this page. If this stays, the log of the container secret-writer in"
            " the admin's pod says why."
        )
    return ""


def _manifest(origin: str) -> _Manifest:
    return {
        "name": f"teatree sign-in {secrets.token_hex(3)}",
        "description": "Signs people in to one teatree instance. It asks for no permission.",
        "url": origin,
        "redirect_url": f"{origin}{reverse(RETURN_ROUTE, urlconf=DASHBOARD_ROUTES)}",
        "callback_urls": [f"{origin}{sign_in_callback_path(_FORGE)}"],
        "public": False,
        "default_permissions": {},
        "default_events": [],
        "request_oauth_on_install": False,
        "hook_attributes": {"url": _NO_WEBHOOK_URL, "active": False},
    }


def _pending(request: "HttpRequest", origin: str) -> _Pending | None:
    """The set-up this session has open at *origin* for the signed-in admin; ``None`` when there is none in time."""
    pending = request.session.get(_PENDING)
    if (
        isinstance(pending, dict)
        and pending.get("origin") == origin
        and pending.get("admin") == str(request.user.pk)
        and time.time() <= float(pending.get("expires", 0))
    ):
        return cast("_Pending", pending)
    return None


def _origin(request: "HttpRequest") -> str:
    return f"{request.scheme}://{request.get_host()}"


def prepare(request: "HttpRequest") -> GitHubSetUp:
    """What the page shows: why it cannot connect, or the form that takes the manifest to GitHub."""
    origin = _origin(request)
    connected_at = sign_in_origin(_FORGE)
    if problem := _problem(origin):
        return GitHubSetUp(origin, problem, connected_at)
    # A page opened twice keeps the state of the first, so whichever one the admin confirms from is known here.
    pending = _pending(request, origin)
    state = pending["state"] if pending is not None else secrets.token_urlsafe(32)
    request.session[_PENDING] = {
        "state": state,
        "origin": origin,
        "admin": str(request.user.pk),
        "expires": time.time() + _LIFETIME_SECONDS,
    }
    action = f"{APPS_PAGE}/new?{urlencode({'state': state})}"
    return GitHubSetUp(origin, "", connected_at, action, json.dumps(_manifest(origin)))


@sensitive_variables("app")
def finish(request: "HttpRequest") -> str:
    """Take over the app GitHub made and offer it on the sign-in page; return what the admin can do now."""
    origin = _origin(request)
    pending = _pending(request, origin)
    request.session.pop(_PENDING, None)
    state, code = request.GET.get("state", ""), request.GET.get("code", "")
    if pending is None or not secrets.compare_digest(state.encode(), pending["state"].encode()):
        message = (
            "This answer from GitHub was not asked for here, or it came after an hour. Press Connect GitHub again."
        )
        raise GitHubSetUpError(message)
    if not code:
        message = "GitHub made no app. Press Connect GitHub again when you want to."
        raise GitHubSetUpError(message)
    app = _NewApp.redeem(code)
    app.keep(origin)
    if app.owner.is_person and _hold_the_confirming_account(request.user, app.owner):
        return f"GitHub is connected, and the GitHub account {app.owner.login} signs in here as you."
    return "GitHub is connected. People an admin invited can sign in with it."


def _hold_the_confirming_account(admin: "AbstractBaseUser", owner: _Owner) -> bool:
    """The person who confirmed the app on GitHub is the signed-in admin, so that account becomes their sign-in.

    An account another person holds stays theirs, and an admin already known by another account's id keeps it.
    """
    with transaction.atomic():
        held = OperatorIdentity.objects.select_for_update().filter(platform=_FORGE)
        same_account = Q(external_id=owner.external_id) | Q(handle=owner.login.casefold())
        own = held.filter(user=admin).first()
        if held.exclude(user=admin).filter(same_account).exists() or (
            own is not None and own.external_id not in {"", owner.external_id}
        ):
            return False
        if own is None:
            own = OperatorIdentity(user=admin, platform=_FORGE, handle=owner.login)
            own.save()
        own.bind_account(external_id=owner.external_id, handle=owner.login)
        return True
