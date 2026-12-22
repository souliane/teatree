"""The one check of a signed sign-in token on the HTTP MCP server, and the provider keys it is checked against.

Both sign-in modes run it: the Identity-Aware Proxy's assertion and an OpenID Connect provider's bearer token differ
only in the header that carries them, the issuer, the audience, the accepted algorithms and where the keys live.
"""

import math
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Protocol

import jwt

from teatree.core.models.operator_identity import GoogleSignIn
from teatree.utils.sign_in_provider_http import ProviderClient, ProviderReadError, read_document

KEYS_LIFESPAN_SECONDS = 300
REFETCH_COOLDOWN_SECONDS = 30
_REQUIRED_CLAIMS = ("exp", "iat", "aud", "iss", "email")


class SignInRefusalError(Exception):
    pass


class SignInVerifier(Protocol):
    @property
    def source(self) -> str: ...

    @property
    def challenge(self) -> str: ...

    def sign_in_of(self, headers: Mapping[str, str]) -> GoogleSignIn: ...


def fetch_json(http: ProviderClient, url: str) -> Mapping[str, object]:
    try:
        return read_document(http, url)
    except ProviderReadError as unread:
        raise SignInRefusalError(str(unread)) from unread


def verified_flag(claims: Mapping[str, object]) -> bool | None:
    value = claims.get("email_verified")
    if value is None:
        return None
    return value is True or str(value).casefold() == "true"


@dataclass(frozen=True, slots=True)
class _Key:
    key: jwt.PyJWK
    declared_algorithm: str


class ProviderKeys:
    """A provider's public keys, kept for a short time; an unknown key id refetches them at most once per cooldown."""

    def __init__(
        self, keys_url: Callable[[], str], *, http: ProviderClient, clock: Callable[[], float] = time.monotonic
    ) -> None:
        self._keys_url = keys_url
        self._http = http
        self._clock = clock
        self._lock = threading.Lock()
        self._keys: dict[str, _Key] = {}
        self._fetched_at = -math.inf
        self._attempted_at = -math.inf

    def key_for(self, kid: str, algorithm: str) -> jwt.PyJWK:
        with self._lock:
            now = self._clock()
            expired = now - self._fetched_at >= KEYS_LIFESPAN_SECONDS
            if (expired or kid not in self._keys) and now - self._attempted_at >= REFETCH_COOLDOWN_SECONDS:
                self._attempted_at = now
                self._keys, self._fetched_at = self._fetch(), now
            elif expired:
                msg = f"the sign-in provider's keys are stale; last asked under {REFETCH_COOLDOWN_SECONDS} s ago"
                raise SignInRefusalError(msg)
            found = self._keys.get(kid)
        if found is None:
            msg = f"no key {kid!r} in the sign-in provider's key set"
            raise SignInRefusalError(msg)
        if found.declared_algorithm and found.declared_algorithm != algorithm:
            msg = f"key {kid!r} is for {found.declared_algorithm}, the token says {algorithm}"
            raise SignInRefusalError(msg)
        return found.key

    def _fetch(self) -> dict[str, _Key]:
        document = fetch_json(self._http, self._keys_url())
        entries = document.get("keys")
        if not isinstance(entries, list):
            msg = "the sign-in provider's key set has no keys"
            raise SignInRefusalError(msg)
        keys: dict[str, _Key] = {}
        for entry in entries:
            if not isinstance(entry, dict) or not (kid := str(entry.get("kid", ""))):
                continue
            try:
                keys[kid] = _Key(jwt.PyJWK.from_dict(entry), str(entry.get("alg", "")))
            except jwt.PyJWTError:
                continue
        return keys


@dataclass(frozen=True, slots=True)
class TokenCheck:
    issuer: str
    audience: str
    algorithms: frozenset[str]
    keys: ProviderKeys
    leeway_seconds: int = 0

    def claims_of(self, token: str) -> Mapping[str, object]:
        try:
            header = jwt.get_unverified_header(token)
            algorithm = str(header.get("alg", ""))
            if algorithm not in self.algorithms:
                msg = f"algorithm {algorithm!r} is not one of {sorted(self.algorithms)}"
                raise SignInRefusalError(msg)
            key = self.keys.key_for(str(header.get("kid", "")), algorithm)
            return jwt.decode(
                token,
                key.key,
                algorithms=[algorithm],
                audience=self.audience,
                issuer=self.issuer,
                leeway=self.leeway_seconds,
                options={"require": list(_REQUIRED_CLAIMS)},
            )
        except jwt.PyJWTError as invalid:
            msg = f"the token is not valid: {invalid}"
            raise SignInRefusalError(msg) from invalid
