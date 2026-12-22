"""Operator OAuth sign-in and user-scoped forge grants."""

import base64
import hashlib
import hmac
import logging
import secrets
import time
from datetime import timedelta
from http import HTTPStatus
from typing import TYPE_CHECKING, TypedDict, cast
from urllib.parse import urlencode

import httpx
from django.conf import settings
from django.contrib.auth import login
from django.db import IntegrityError, transaction
from django.http import HttpResponse, HttpResponseBadRequest, HttpResponseForbidden, HttpResponseRedirect
from django.shortcuts import redirect
from django.utils import timezone
from django.utils.http import url_has_allowed_host_and_scheme
from django.views.decorators.http import require_GET

from teatree.backends.forge_pool import client_for_url
from teatree.core.models import OnBehalfApproval, OperatorGrant, OperatorIdentity
from teatree.core.models.operator_grant import OperatorGrantTokens
from teatree.core.operator_auth.dashboard_roles import may_use_forge_account
from teatree.core.operator_auth.grant_renewal import GrantRenewal, OperatorOAuthUnavailableError
from teatree.core.operator_auth.landing import default_landing
from teatree.core.operator_auth.sign_in_forges import (
    SIGN_IN,
    login_names_an_account,
    sign_in_app,
    sign_in_origin,
    sign_in_page,
)
from teatree.utils.forge import GITHUB_API_URL
from teatree.utils.secrets import SecretStoreError, read_pass, remove_pass

if TYPE_CHECKING:
    from django.contrib.auth.models import AbstractBaseUser
    from django.http import HttpRequest

logger = logging.getLogger(__name__)
_BACKEND = settings.AUTHENTICATION_BACKENDS[0]
_STATE_LIFETIME_SECONDS = 600
_TIMEOUT_SECONDS = 10.0


class _PendingLogin(TypedDict):
    forge: str
    state: str
    verifier: str
    expires: float
    next: str
    initiator: str
    purpose: str


def _secret(app: dict[str, str], forge: str) -> str:
    value = read_pass(app["client_secret_pass_key"])
    if not value:
        raise OperatorOAuthUnavailableError(forge)
    return value


@require_GET
def start_login(request: "HttpRequest", forge: str) -> HttpResponse:
    return _start_authorization(request, forge, purpose="login")


@require_GET
def start_approval_consent(request: "HttpRequest", forge: str) -> HttpResponse:
    if not may_use_forge_account(request.user):
        return HttpResponseForbidden("sign in as an approved operator before granting approvals")
    return _start_authorization(request, forge, purpose="approvals")


def _start_authorization(request: "HttpRequest", forge: str, *, purpose: str) -> HttpResponse:
    if (sign_in := SIGN_IN.get(forge)) is None:
        return HttpResponseBadRequest("unsupported forge")
    try:
        app = sign_in_app(forge)
    except (OperatorOAuthUnavailableError, ValueError, TypeError):
        return HttpResponse("operator OAuth app is unavailable; configure operator_oauth_apps", status=503)
    state = secrets.token_urlsafe(32)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    next_path = request.GET.get("next", "")
    if not url_has_allowed_host_and_scheme(
        next_path, allowed_hosts={request.get_host()}, require_https=request.is_secure()
    ):
        next_path = default_landing()
    request.session["operator_oauth_pending"] = {
        "forge": forge,
        "state": state,
        "verifier": verifier,
        "expires": time.time() + _STATE_LIFETIME_SECONDS,
        "next": next_path,
        "initiator": str(request.user.pk) if request.user.is_authenticated else "",
        "purpose": purpose,
    }
    params = {
        "client_id": app["client_id"],
        "redirect_uri": app["redirect_uri"],
        "response_type": "code",
        "state": state,
        "code_challenge": challenge,
        "code_challenge_method": "S256",
    }
    if scope := sign_in.login_scope if purpose == "login" else sign_in.approval_scope:
        params["scope"] = scope
    return HttpResponseRedirect(f"{sign_in.base(app)}{sign_in.authorize}?{urlencode(params)}")


def _token_response(
    forge: str, app: dict[str, str], *, grant_type: str, credential: str, verifier: str = ""
) -> OperatorGrantTokens:
    data = {
        "client_id": app["client_id"],
        "client_secret": _secret(app, forge),
        "grant_type": grant_type,
    }
    if grant_type == "authorization_code":
        data.update({"code": credential, "code_verifier": verifier, "redirect_uri": app["redirect_uri"]})
    else:
        data["refresh_token"] = credential
    sign_in = SIGN_IN[forge]
    url = f"{sign_in.base(app)}{sign_in.token}"
    response = client_for_url(url).request(
        "POST",
        url,
        payload=urlencode(data),
        headers={"Accept": "application/json", "Content-Type": "application/x-www-form-urlencoded"},
        timeout=_TIMEOUT_SECONDS,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or not payload.get("access_token"):
        raise OperatorOAuthUnavailableError(forge)
    now = timezone.now()
    refresh_token = payload.get("refresh_token")
    refresh_seconds = payload.get("refresh_token_expires_in")
    expires_seconds = payload.get("expires_in")
    if expires_seconds is None and payload.get("refresh_token"):
        raise OperatorOAuthUnavailableError(forge)
    return OperatorGrantTokens(
        access_token=str(payload["access_token"]),
        refresh_token=refresh_token.strip() if isinstance(refresh_token, str) else "",
        expires_at=now + timedelta(seconds=int(expires_seconds)) if expires_seconds is not None else now,
        refresh_expires_at=now + timedelta(seconds=int(refresh_seconds)) if refresh_seconds is not None else None,
        scope=str(payload.get("scope", "")),
    )


def _profile_response(forge: str, app: dict[str, str], access_token: str) -> httpx.Response:
    url = SIGN_IN[forge].profile_url(app)
    headers = {"Authorization": f"Bearer {access_token}", "Accept": "application/json"}
    return client_for_url(url).get(url, headers=headers, timeout=_TIMEOUT_SECONDS)


def _forge_identity(forge: str, app: dict[str, str], access_token: str) -> tuple[str, str]:
    response = _profile_response(forge, app, access_token)
    response.raise_for_status()
    profile = response.json()
    handle = profile.get(SIGN_IN[forge].handle_field)
    external_id = profile.get("id")
    if not handle or external_id is None:
        raise OperatorOAuthUnavailableError(forge)
    return str(external_id), str(handle)


def _consume_pending(request: "HttpRequest", forge: str) -> _PendingLogin | None:
    pending = request.session.pop("operator_oauth_pending", None)
    state = request.GET.get("state", "")
    if not isinstance(pending, dict):
        return None
    initiator = str(request.user.pk) if request.user.is_authenticated else ""
    fresh = (
        pending.get("forge") == forge
        and state
        and state.isascii()
        and hmac.compare_digest(state, str(pending.get("state", "")))
        and time.time() <= float(pending.get("expires", 0))
        and pending.get("initiator", "") == initiator
    )
    return cast("_PendingLogin", pending) if fresh else None


def _admit_forge_account(forge: str, external_id: str, handle: str) -> "AbstractBaseUser | None":
    with transaction.atomic():
        identity = OperatorIdentity.objects.select_for_update().filter(platform=forge, external_id=external_id).first()
        if identity is None and login_names_an_account(forge):
            identity = (
                OperatorIdentity.objects.select_for_update()
                .filter(platform=forge, handle=handle.casefold(), external_id="")
                .first()
            )
        if identity is None or not may_use_forge_account(identity.user):
            return None
        identity.bind_account(external_id=external_id, handle=handle)
        return identity.user


_LOGIN_FAILURES = (
    IntegrityError,
    SecretStoreError,
    OperatorOAuthUnavailableError,
    httpx.HTTPError,
    ValueError,
    KeyError,
    TypeError,
    OverflowError,
)


def _failed(request: "HttpRequest", forge: str, exc: Exception, *, purpose: str) -> HttpResponse:
    if purpose == "login":
        title = SIGN_IN[forge].title
        if isinstance(exc, IntegrityError):
            taken = f"Another person here already holds this {title} account. An administrator can say who is who."
            return sign_in_page(request, refusal=taken, status=HTTPStatus.FORBIDDEN)
        failed = f"{title} did not complete the sign-in ({type(exc).__name__}). Try again, or run `t3 login {forge}`."
        return sign_in_page(request, refusal=failed, status=HTTPStatus.BAD_GATEWAY)
    if isinstance(exc, IntegrityError):
        return HttpResponseForbidden("forge handle already belongs to another approved account")
    if isinstance(exc, SecretStoreError):
        return HttpResponse(f"the approval consent could not be stored: {exc}", status=503)
    remedy = f"t3 login {forge} --approvals"
    return HttpResponse(f"operator OAuth login failed: {type(exc).__name__}; run `{remedy}`", status=502)


@require_GET
def finish_login(request: "HttpRequest", forge: str) -> HttpResponse:
    pending = _consume_pending(request, forge)
    if pending is None:
        where = f" at {origin}/login/" if (origin := sign_in_origin(forge)) else ""
        late = f"This sign-in did not start here, or it took longer than ten minutes. Sign in again{where}."
        return sign_in_page(request, refusal=late, status=HTTPStatus.FORBIDDEN)
    title = SIGN_IN[forge].title
    code = request.GET.get("code", "")
    if not code:
        stopped = f"{title} did not sign you in ({request.GET.get('error') or 'it sent no code'}). Sign in again."
        return sign_in_page(request, refusal=stopped, status=HTTPStatus.BAD_REQUEST)
    try:
        app = sign_in_app(forge)
        tokens = _token_response(
            forge, app, grant_type="authorization_code", credential=code, verifier=pending["verifier"]
        )
        external_id, handle = _forge_identity(forge, app, tokens.access_token)
        user = _admit_forge_account(forge, external_id, handle)
    except _LOGIN_FAILURES as exc:
        return _failed(request, forge, exc, purpose=pending["purpose"])
    if user is None:
        uninvited = (
            f"The {title} account {handle} has no invitation here. "
            "Ask an administrator to invite you, then sign in again."
        )
        return sign_in_page(request, refusal=uninvited, status=HTTPStatus.FORBIDDEN)
    return _complete_authorization(request, forge, pending, tokens, user)


def _complete_authorization(
    request: "HttpRequest", forge: str, pending: _PendingLogin, tokens: OperatorGrantTokens, user: "AbstractBaseUser"
) -> HttpResponse:
    destination = pending["next"] or default_landing()
    if pending.get("purpose") == "approvals":
        if not request.user.is_authenticated or request.user.pk != user.pk or not tokens.refresh_token:
            return HttpResponseForbidden(
                "approval consent must match the signed-in operator and include a refresh grant"
                " (on GitHub: a GitHub App whose user tokens expire)"
            )
        try:
            OperatorGrant.objects.store(user=user, forge=forge, tokens=tokens)
        except _LOGIN_FAILURES as exc:
            return _failed(request, forge, exc, purpose="approvals")
        return redirect(destination)
    if pending.get("purpose") != "login":
        return HttpResponseForbidden("operator OAuth purpose invalid")
    request.session.flush()
    login(request, user, backend=_BACKEND)
    return redirect(destination)


def _exchange_refresh(forge: str, refresh_token: str) -> OperatorGrantTokens:
    return _token_response(forge, sign_in_app(forge), grant_type="refresh_token", credential=refresh_token)


_RENEWAL = GrantRenewal(_exchange_refresh)


def refresh_due_approval_grants() -> None:
    _RENEWAL.refresh_due()


def operator_access_token(user: "AbstractBaseUser", forge: str, *, consent: OnBehalfApproval | None = None) -> str:
    grant, tokens = _RENEWAL.fresh(user, forge)
    if consent is not None:
        return grant.token_for(
            consent.action, consent.target, consent.approver_id, consent_id=consent.pk, tokens=tokens
        )
    return tokens.access_token


def _revoke_gitlab_tokens(app: dict[str, str], secret: str, tokens: tuple[str, ...]) -> None:
    url = f"{SIGN_IN['gitlab'].base(app)}/oauth/revoke"
    for token in tokens:
        response = client_for_url(url).request(
            "POST",
            url,
            payload=urlencode({"client_id": app["client_id"], "client_secret": secret, "token": token}),
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            timeout=_TIMEOUT_SECONDS,
        )
        response.raise_for_status()


def _revoke_github_grant(app: dict[str, str], secret: str, access: str) -> None:
    """GitHub takes back the whole grant (every token of it) for the app's client, authenticated as the app."""
    url = f"{GITHUB_API_URL}/applications/{app['client_id']}/grant"
    credentials = base64.b64encode(f"{app['client_id']}:{secret}".encode()).decode()
    response = client_for_url(url).request(
        "DELETE",
        url,
        payload={"access_token": access},
        headers={"Authorization": f"Basic {credentials}", "Accept": "application/json"},
        timeout=_TIMEOUT_SECONDS,
    )
    response.raise_for_status()


def revoke_operator_grant(user: "AbstractBaseUser", forge: str) -> None:
    app = sign_in_app(forge)
    grant = OperatorGrant.objects.filter(user=user, forge=forge).first()
    if grant is None:
        raise OperatorOAuthUnavailableError(forge)
    grant, tokens = _RENEWAL.fresh(user, forge)
    access = tokens.access_token
    secret = _secret(app, forge)
    if forge == "github":
        _revoke_github_grant(app, secret, access)
    else:
        _revoke_gitlab_tokens(app, secret, (access, tokens.refresh_token))
    verification = _profile_response(forge, app, access)
    if verification.status_code != httpx.codes.UNAUTHORIZED:
        message = f"operator {forge} grant is still active or could not be verified"
        raise RuntimeError(message)
    try:
        remove_pass(grant.entry)
    except SecretStoreError:
        logger.warning("the revoked %s approval consent of user %s stays stored, unusable", forge, user.pk)
    grant.delete()
