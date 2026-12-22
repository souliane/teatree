"""A GitHub App installation token for one repository: a JWT signed with the App key, minted, cached under its hour."""

import base64
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Final, NoReturn

from teatree.backends.github.api import api_app_call
from teatree.types import RawAPIDict
from teatree.utils.run import CommandFailedError

JWT_BACKDATE: Final = timedelta(seconds=60)
JWT_LIFETIME: Final = timedelta(minutes=9)
TOKEN_REFRESH_MARGIN: Final = timedelta(minutes=5)
#: The installation permission that lets the token push and open pull requests, on the ladder's levels.
_CONTENT_LEVELS: Final = {"write": 30, "read": 20}


class AppAuthError(ValueError):
    pass


def _refuse(what: str, detail: str, *, cause: BaseException | None = None) -> NoReturn:
    message = f"GitHub App {what}: {detail}"
    raise AppAuthError(message) from cause


def _base64url(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def sign_app_jwt(app_id: int, private_key_pem: str, *, now: datetime) -> str:
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import padding, rsa

    try:
        key = serialization.load_pem_private_key(private_key_pem.encode(), password=None)
    except (ValueError, TypeError) as exc:
        _refuse("private key", "not an unencrypted RSA key in PEM form", cause=exc)
    if not isinstance(key, rsa.RSAPrivateKey):
        _refuse("private key", "not an RSA key")
    claims = {
        "iat": int((now - JWT_BACKDATE).timestamp()),
        "exp": int((now + JWT_LIFETIME).timestamp()),
        "iss": str(app_id),
    }
    signing_input = ".".join(
        _base64url(json.dumps(part, separators=(",", ":")).encode())
        for part in ({"alg": "RS256", "typ": "JWT"}, claims)
    )
    signature = key.sign(signing_input.encode(), padding.PKCS1v15(), hashes.SHA256())
    return f"{signing_input}.{_base64url(signature)}"


@dataclass(frozen=True, slots=True)
class TokenRequest:
    """What one installation token may reach: named repositories or repository ids, and the permissions asked."""

    installation_id: int
    permissions: tuple[tuple[str, str], ...]
    repositories: tuple[str, ...] = ()
    repository_ids: tuple[int, ...] = ()

    @property
    def body(self) -> RawAPIDict:
        if not self.repositories and not self.repository_ids:
            _refuse("installation token", "refusing a token for no repository; GitHub reads that as every repository")
        narrowed = {"repositories": list(self.repositories)} if self.repositories else {}
        ids = {"repository_ids": list(self.repository_ids)} if self.repository_ids else {}
        return {**narrowed, **ids, "permissions": dict(self.permissions)}


@dataclass(frozen=True, slots=True)
class InstallationToken:
    token: str = field(repr=False)
    expires_at: datetime
    permissions: dict[str, str] = field(default_factory=dict)

    def is_fresh(self, now: datetime) -> bool:
        return self.expires_at - TOKEN_REFRESH_MARGIN > now

    @property
    def level(self) -> int:
        return _CONTENT_LEVELS.get(self.permissions.get("contents", ""), 0)


def _utcnow() -> datetime:
    return datetime.now(UTC)


class InstallationTokens:
    """One minted token per request, reused until five minutes before it ends."""

    def __init__(self, *, clock: Callable[[], datetime] = _utcnow) -> None:
        self._clock = clock
        self._tokens: dict[tuple[int, TokenRequest], InstallationToken] = {}

    def token(self, app_id: int, private_key: str, request: TokenRequest) -> InstallationToken:
        key = (app_id, request)
        cached = self._tokens.get(key)
        if cached is not None and cached.is_fresh(self._clock()):
            return cached
        minted = self._mint(app_id, private_key, request)
        self._tokens[key] = minted
        return minted

    def _mint(self, app_id: int, private_key: str, request: TokenRequest) -> InstallationToken:
        body = request.body
        jwt = sign_app_jwt(app_id, private_key, now=self._clock())
        endpoint = f"app/installations/{request.installation_id}/access_tokens"
        try:
            answer = api_app_call("POST", endpoint, body, bearer=jwt)
        except CommandFailedError as exc:
            _refuse("installation token", exc.stderr, cause=exc)
        token, expires, permissions = answer.get("token"), answer.get("expires_at"), answer.get("permissions")
        if not isinstance(token, str) or not token or not isinstance(expires, str):
            _refuse("installation token", "the answer carries no token")
        granted = {str(key): str(value) for key, value in permissions.items()} if isinstance(permissions, dict) else {}
        return InstallationToken(token, datetime.fromisoformat(expires), granted)


TOKENS: Final = InstallationTokens()


def reported_repo_ids(app_id: int, private_key: str, installation_id: int, repo_ids: tuple[int, ...]) -> list[int]:
    """The ids GitHub reports in the installation: a token narrowed to ids it does not report is not minted."""

    def mints(ids: tuple[int, ...]) -> bool:
        try:
            TOKENS.token(
                app_id, private_key, TokenRequest(installation_id, (("metadata", "read"),), repository_ids=ids)
            )
        except AppAuthError:
            return False
        return True

    return (
        sorted(repo_ids)
        if mints(tuple(sorted(repo_ids)))
        else [repo_id for repo_id in sorted(repo_ids) if mints((repo_id,))]
    )


def app_slug(app_id: int, private_key: str, *, now: datetime) -> str:
    """The App's slug, read from its own record with its JWT: its pull requests are authored by ``<slug>[bot]``."""
    try:
        record = api_app_call("GET", "app", None, bearer=sign_app_jwt(app_id, private_key, now=now))
    except CommandFailedError as exc:
        _refuse("app record", exc.stderr, cause=exc)
    if not isinstance(slug := record.get("slug"), str) or not slug:
        _refuse("app record", "the answer names no slug")
    return slug
