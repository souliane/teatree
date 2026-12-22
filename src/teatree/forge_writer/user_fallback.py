import json
import logging
import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import TypedDict
from urllib.parse import quote

import httpx

from teatree.forge_identity.entries import FACTORY_BOT_ACCOUNT
from teatree.forge_identity.introspect import ON_BEHALF_SCOPE, TokenFacts, api_get, minimum_refusal, token_facts
from teatree.forge_writer.fingerprint import fingerprint
from teatree.forge_writer.policy import Admitted, authored_by, person_edit_refusal, user_payload
from teatree.forge_writer.secret_fetch import (
    GCP_ENTRY,
    INVALID,
    UNAVAILABLE,
    SecretAnswer,
    SecretUnreadableError,
    fetch_secret,
)
from teatree.forge_writer.secret_names import DEFAULT_USER_FALLBACK_NAME, USER_FALLBACK_NAME_SETTING
from teatree.forge_writer.transport import NoWriteTokenError
from teatree.forge_writer.venue import pinned_api
from teatree.forge_writes.bot_authored_repos import bot_authored_slugs
from teatree.secret_store.secret_registry import user_secret_id
from teatree.secret_store.secret_value import one_line_value
from teatree.types import RawAPIDict
from teatree.utils.gitlab_project_path import canonical_project_path

logger = logging.getLogger(__name__)

_TTL = 600.0
OK = "ok"
EMPTY = "empty"
#: GitLab's answers that say the token itself is refused, not that GitLab could not be reached.
_REFUSED_TOKEN = frozenset({401, 403, 404})
EVERY_PROJECT = "*"
USER_LANE_REMEDY = (
    f"list this project with an api-scoped token in the forge writer's MR secret ({USER_FALLBACK_NAME_SETTING}), "
    f"or give {FACTORY_BOT_ACCOUNT} Developer on it"
)


def fetch_user_secret() -> str:
    return fetch_secret(os.environ.get(USER_FALLBACK_NAME_SETTING) or DEFAULT_USER_FALLBACK_NAME)


def person_store(account: str) -> "UserFallbackStore":
    """*account*'s own dashboard token, read again for every request the writer serves."""

    def own_token() -> SecretAnswer:
        container = user_secret_id("gitlab", account)
        grant = {
            "handle": account,
            "token": fetch_secret(container),
            "projects": [EVERY_PROJECT],
            "until": date.max.isoformat(),
            "ref": container,
        }
        return SecretAnswer(json.dumps(grant), GCP_ENTRY)

    return UserFallbackStore(fetch=own_token, admits=None, noun=f"{account}'s own GitLab token")


def outside_factory_repositories(paths: set[str]) -> bool:
    return not paths & bot_authored_slugs()


def inside_factory_repositories(paths: set[str]) -> bool:
    return paths <= bot_authored_slugs()


@dataclass(frozen=True, slots=True)
class UserGrant:
    handle: str
    token: str = field(repr=False)
    projects: dict[str, int]
    until: date
    ref: str
    facts: TokenFacts
    every_project: bool = False

    @property
    def label(self) -> str:
        return f"as {self.handle} (user_fallback fp:{fingerprint(self.token)}, until {self.until})"


class UserHealth(TypedDict):
    problem: str
    source: str
    error_class: str
    handle: str
    projects: list[str]
    until: str
    fingerprint: str
    ref: str


class UserFallbackStore:
    def __init__(
        self,
        *,
        fetch: Callable[[], str | SecretAnswer] = fetch_user_secret,
        clock: Callable[[], float] = time.monotonic,
        admits: Callable[[set[str]], bool] | None = outside_factory_repositories,
        noun: str = "user fallback",
    ) -> None:
        self._fetch, self._clock, self._admits, self._noun = fetch, clock, admits, noun
        self._grant: UserGrant | None = None
        self._at: float | None = None
        self._read_step = ""
        self._lock = threading.Lock()
        self.problem = f"{noun} is not loaded"
        self.source = ""
        self.error_class = ""

    @staticmethod
    def _object(endpoint: str, token: str) -> RawAPIDict:
        body = api_get(endpoint, token, api=pinned_api()).json()
        if not isinstance(body, dict):
            raise TypeError
        return body

    def _read(self) -> str:
        answer = self._fetch()
        text, self.source = (answer.text, answer.source) if isinstance(answer, SecretAnswer) else (answer, GCP_ENTRY)
        if not text.strip():
            raise _EmptyPoolError
        return text

    def _load(self) -> UserGrant:
        self._read_step = "secret"
        raw = json.loads(self._read())
        if not isinstance(raw, dict):
            raise TypeError
        handle, token, projects, ref = (raw[key] for key in ("handle", "token", "projects", "ref"))
        until = date.fromisoformat(raw["until"])
        if not isinstance(handle, str) or not handle or not isinstance(ref, str) or not ref:
            raise ValueError
        if not isinstance(token, str):
            raise TypeError
        token = one_line_value(token)
        every_project = self._admits is None and projects == [EVERY_PROJECT]
        if every_project:
            projects = []
        elif not isinstance(projects, list) or not projects or any(not isinstance(path, str) for path in projects):
            raise ValueError
        paths = [canonical_project_path(path) for path in projects]
        admitted = self._admits is None or self._admits(set(paths))
        if not all(paths) or not admitted or until <= datetime.now(UTC).date():
            raise ValueError
        self._read_step = "token"
        facts = token_facts(token, api=pinned_api())
        if minimum_refusal(facts, account=handle, needed=(ON_BEHALF_SCOPE,)):
            raise ValueError
        learnt = {}
        for path in paths:
            self._read_step = f"project {path}"
            project_id = self._object(f"projects/{quote(path, safe='')}", token)["id"]
            if not isinstance(project_id, int):
                raise TypeError
            learnt[path] = project_id
        return UserGrant(handle.casefold(), token, learnt, until, ref, facts, every_project)

    def grant(self) -> UserGrant:
        with self._lock:
            if self._at is None or self._clock() - self._at >= _TTL:
                self._at = self._clock()
                try:
                    self._grant = self._load()
                except (SecretUnreadableError, httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
                    self._grant, self._at = None, None
                    self.error_class = _class_of(exc)
                    if isinstance(exc, SecretUnreadableError):
                        self.source = exc.source
                    cause = f"{self.error_class}: {type(exc).__name__} during the {self._read_step} read"
                    self.problem = (
                        f"the {self._noun} secret or its account, scopes and expiry could not be verified ({cause})"
                    )
                    logger.warning("the %s load failed (%s)", self._noun, cause)
                else:
                    self.problem, self.error_class = "", OK
            grant = self._grant
        today = datetime.now(UTC).date()
        if grant is None or today >= min(grant.until, grant.facts.expires_on):
            raise NoWriteTokenError(self.problem or f"the {self._noun} authorization or token has expired")
        return grant

    def refresh_soon(self) -> None:
        with self._lock:
            self._at = None

    def path_for(self, project_ref: str) -> str:
        grant = self.grant()
        if project_ref.isdecimal():
            return next((path for path, number in grant.projects.items() if number == int(project_ref)), "")
        path = canonical_project_path(project_ref)
        return path if grant.every_project or path in grant.projects else ""

    def token_for(self, project_ref: str) -> str:
        return self.grant().token if self.path_for(project_ref) else ""

    def prepare(self, admitted: Admitted, method: str, payload: object) -> dict[str, str | bool]:
        try:
            return self._prepare(admitted, method, user_payload(admitted, payload))
        except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
            msg = f"the user MR request could not be verified ({type(exc).__name__})"
            raise NoWriteTokenError(msg) from exc

    def _prepare(self, admitted: Admitted, method: str, fields: dict[str, str | bool]) -> dict[str, str | bool]:
        grant = self.grant()
        path = self.path_for(admitted.project_ref)
        if not path:
            msg = "the writer user authorization does not list this project"
            raise NoWriteTokenError(msg)
        project = f"projects/{quote(path, safe='')}"
        if method.upper() == "PUT":
            item = self._object(f"{project}/{admitted.item}", grant.token)
            if not authored_by(item, author_key="author", account={"id": grant.facts.user_id}):
                msg = "the user lane cannot edit a merge request authored by another account"
                raise NoWriteTokenError(msg)
            if refused := person_edit_refusal(path, fields, item):
                raise NoWriteTokenError(refused)
        elif not fields.get("target_branch"):
            default = self._object(project, grant.token).get("default_branch")
            if not isinstance(default, str) or not default:
                msg = "the project default branch could not be established"
                raise NoWriteTokenError(msg)
            fields["target_branch"] = default
        return fields

    def label(self) -> str:
        return self.grant().label

    def health(self) -> UserHealth:
        grant = self._grant
        problem = self.problem
        if grant and datetime.now(UTC).date() >= min(grant.until, grant.facts.expires_on):
            problem = f"the {self._noun} authorization or token has expired"
        return {
            "problem": problem,
            "source": self.source,
            "error_class": self.error_class,
            "handle": grant.handle if grant else "",
            "projects": ([EVERY_PROJECT] if grant.every_project else sorted(grant.projects)) if grant else [],
            "until": str(grant.until) if grant else "",
            "fingerprint": fingerprint(grant.token) if grant else "",
            "ref": grant.ref if grant else "",
        }


class _EmptyPoolError(ValueError):
    pass


def _class_of(exc: Exception) -> str:
    if isinstance(exc, SecretUnreadableError):
        return exc.error_class
    if isinstance(exc, _EmptyPoolError):
        return EMPTY
    if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in _REFUSED_TOKEN:
        return INVALID
    return UNAVAILABLE if isinstance(exc, httpx.HTTPError) else INVALID
