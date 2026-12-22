"""The only reader of the factory bot's token for the writer: it lives in this process's memory and nowhere else."""

import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from teatree.forge_identity.introspect import UNREADABLE_ERRORS, access_level, api_get, signed_in_user
from teatree.forge_writer.fingerprint import fingerprint
from teatree.forge_writer.secret_fetch import UNAVAILABLE, SecretUnreadableError, fetch_secret
from teatree.forge_writer.secret_names import DEFAULT_GITLAB_BOT_NAME, GITLAB_BOT_NAME_SETTING
from teatree.forge_writer.venue import pinned_api
from teatree.utils.gitlab_project_path import canonical_project_path, read_project_path

TTL_SECONDS = 600.0
RETRY_AFTER_PROBLEM_SECONDS = 60.0
POSITIVE_MEMBERSHIP_SECONDS = 60.0
NEGATIVE_MEMBERSHIP_SECONDS = 300.0
UNREAD_MEMBERSHIP_SECONDS = 10.0
_MEASURE_ATTEMPTS = 2
REPORTER = 20
UNCONFIRMED = "unconfirmed"
EMPTY = "empty"


def fetch_from_secret_manager() -> str:
    return fetch_secret(os.environ.get(GITLAB_BOT_NAME_SETTING) or DEFAULT_GITLAB_BOT_NAME)


@dataclass(frozen=True, slots=True)
class _Membership:
    path: str
    level: int | None
    at: float

    @property
    def writes(self) -> bool:
        return self.level is not None and self.level >= REPORTER

    @property
    def keeps_for(self) -> float:
        if self.level is None:
            return UNREAD_MEMBERSHIP_SECONDS
        return POSITIVE_MEMBERSHIP_SECONDS if self.writes else NEGATIVE_MEMBERSHIP_SECONDS


@dataclass(frozen=True, slots=True)
class _Loaded:
    token: str
    user_id: int
    account: str
    scopes: tuple[str, ...]
    at: float
    problem: str = ""
    error_class: str = ""
    memberships: dict[str, _Membership] = field(default_factory=dict)


_NOT_LOADED = _Loaded("", 0, "", (), 0.0, problem="the bot's token is not loaded yet", error_class=UNAVAILABLE)
_TOO_OLD = _Loaded(
    "", 0, "", (), 0.0, problem="the held bot token is too old and no refresh has finished", error_class=UNAVAILABLE
)


class BotTokenStore:
    def __init__(
        self,
        *,
        fetch: Callable[[], str] = fetch_from_secret_manager,
        api: str = "",
        clock: Callable[[], float] = time.monotonic,
        ttl: float = TTL_SECONDS,
    ) -> None:
        self._fetch = fetch
        self._api = api.rstrip("/") or pinned_api()
        self._clock = clock
        self._ttl = ttl
        self._max_age = 2 * ttl
        self._lock = threading.Lock()
        self._loaded: _Loaded | None = None
        self._refreshing = False

    def token_for(self, project_ref: str) -> str:
        loaded = self._current()
        return loaded.token if loaded.token and self._membership(loaded, project_ref).writes else ""

    def path_for(self, project_ref: str) -> str:
        if not project_ref.isdecimal():
            return canonical_project_path(project_ref)
        loaded = self._current()
        return self._membership(loaded, project_ref).path if loaded.token else ""

    def refusal_reason(self, project_ref: str) -> str:
        loaded = self._current()
        if not loaded.token:
            return loaded.problem
        with self._lock:
            held = loaded.memberships.get(self._key(project_ref))
        if held and held.level is not None:
            return f"the bot ({loaded.account}) is level {held.level} on {project_ref}, below Reporter ({REPORTER})"
        return f"the bot's ({loaded.account}) membership of {project_ref} could not be read"

    def load(self) -> None:
        loaded = self._load()
        with self._lock:
            self._loaded = loaded

    def label(self) -> str:
        return self._current().account

    def refresh_soon(self) -> None:
        with self._lock:
            if self._refreshing:
                return
            self._refreshing = True
        threading.Thread(target=self._refresh, daemon=True).start()

    def health(self) -> dict[str, object]:
        loaded = self._current()
        with self._lock:
            writable = sorted({held.path for held in loaded.memberships.values() if held.writes and held.path})
        return {
            "readable": not loaded.problem,
            "problem": loaded.problem,
            "error_class": loaded.error_class,
            "account": loaded.account,
            "fingerprint": fingerprint(loaded.token) if loaded.token else "",
            "scopes": list(loaded.scopes),
            "projects": writable,
        }

    def _refresh(self) -> None:
        try:
            self.load()
        finally:
            with self._lock:
                self._refreshing = False

    def _current(self) -> _Loaded:
        loaded = self._loaded
        if loaded is None:
            self.refresh_soon()
            return _NOT_LOADED
        age = self._clock() - loaded.at
        if age >= self._ttl or (loaded.problem and age >= RETRY_AFTER_PROBLEM_SECONDS):
            self.refresh_soon()
        return _TOO_OLD if age >= self._max_age else loaded

    @staticmethod
    def _key(project_ref: str) -> str:
        return project_ref if project_ref.isdecimal() else canonical_project_path(project_ref)

    def _membership(self, loaded: _Loaded, project_ref: str) -> _Membership:
        key = self._key(project_ref)
        with self._lock:
            held = loaded.memberships.get(key)
        if held and self._clock() - held.at < held.keeps_for:
            return held
        measured = self._measure(loaded, key)
        with self._lock:
            loaded.memberships[key] = measured
        return measured

    def _measure(self, loaded: _Loaded, key: str) -> _Membership:
        for attempt in range(_MEASURE_ATTEMPTS):
            try:
                path = read_project_path(key, lambda endpoint: api_get(endpoint, loaded.token, api=self._api).json())
                if not path:
                    break
                level = access_level(path, loaded.token, loaded.user_id, api=self._api)
            except httpx.HTTPError:
                if attempt + 1 < _MEASURE_ATTEMPTS:
                    continue
            except UNREADABLE_ERRORS:
                break
            else:
                return _Membership(path, level, self._clock())
        return _Membership("", None, self._clock())

    def _load(self) -> _Loaded:
        now = self._clock()
        try:
            token = self._fetch().strip()
        except SecretUnreadableError as exc:
            return _Loaded("", 0, "", (), now, problem=f"the secret cannot be read: {exc}", error_class=exc.error_class)
        if not token:
            return _Loaded("", 0, "", (), now, problem="the secret holds no token", error_class=EMPTY)
        try:
            user_id, account = signed_in_user(token, api=self._api)
        except UNREADABLE_ERRORS as exc:
            problem = f"GitLab did not confirm whose token this is ({type(exc).__name__})"
            return _Loaded("", 0, "", (), now, problem=problem, error_class=UNCONFIRMED)
        return _Loaded(token, user_id, account, self._scopes(token), now)

    def _scopes(self, token: str) -> tuple[str, ...]:
        try:
            return tuple(sorted(api_get("personal_access_tokens/self", token, api=self._api).json()["scopes"]))
        except UNREADABLE_ERRORS:
            return ()
