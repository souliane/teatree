"""GitHub's answers to the identity questions: who holds a token, what it may do on a repository, when it ends."""

from datetime import UTC, date, datetime
from typing import Final

import httpx

from teatree.forge_client.pool import api as pooled_http
from teatree.forge_client.pool.pool import retrying_connects
from teatree.forge_identity.introspect import TokenFacts, minimum_refusal
from teatree.types import RawAPIDict
from teatree.utils.forge import GITHUB_API_URL, auth_headers

FORGE_NAME: Final = "GitHub"
#: GitHub's repository roles on the integer levels the ladder compares, strongest first.
ROLE_LEVELS: Final = (("admin", 50), ("maintain", 40), ("push", 30), ("triage", 20), ("pull", 20))
_WRITE_SCOPES: Final = ("repo", "public_repo")
_SCOPES_HEADER: Final = "x-oauth-scopes"
_EXPIRY_HEADER: Final = "github-authentication-token-expiration"
_TIMEOUT_SECONDS: Final = 5.0


def api_get(endpoint: str, token: str) -> httpx.Response:
    response = retrying_connects(
        lambda: pooled_http.get(
            f"{GITHUB_API_URL}/{endpoint}",
            headers=auth_headers("github", token),
            timeout=_TIMEOUT_SECONDS,
        )
    )
    response.raise_for_status()
    return response


def _repository(path: str, token: str) -> RawAPIDict | None:
    try:
        body = api_get(f"repos/{path}", token).json()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == httpx.codes.NOT_FOUND:
            return None
        raise
    if not isinstance(body, dict):
        raise TypeError(path)
    return body


def project_visible(path: str, token: str) -> bool:
    return _repository(path, token) is not None


def signed_in_user(token: str) -> tuple[int, str]:
    user = api_get("user", token).json()
    return int(user["id"]), str(user["login"])


def access_level(path: str, token: str, _user_id: int) -> int:
    """The token holder's role on *path*; a repository that names no role for it reads as no access."""
    repository = _repository(path, token)
    permissions = repository.get("permissions") if repository else None
    if not isinstance(permissions, dict):
        return 0
    return next((level for role, level in ROLE_LEVELS if permissions.get(role) is True), 0)


def _expiry(header: str) -> date:
    if not header.strip():
        return date.max
    return datetime.strptime(header.strip(), "%Y-%m-%d %H:%M:%S %Z").replace(tzinfo=UTC).date()


def token_facts(token: str) -> TokenFacts:
    response = api_get("user", token)
    user = response.json()
    scopes = frozenset(scope.strip() for scope in response.headers.get(_SCOPES_HEADER, "").split(",") if scope.strip())
    expiry = _expiry(response.headers.get(_EXPIRY_HEADER, ""))
    if expiry <= datetime.now(UTC).date():
        raise ValueError
    if not isinstance(user["id"], int) or not isinstance(user["login"], str) or not user["login"]:
        raise ValueError
    return TokenFacts(scopes, user["id"], user["login"].casefold(), expiry)


def token_class_refusal(facts: TokenFacts, *, account: str, reading: bool) -> str:
    # A fine-grained token names no scope and is judged by its repository access alone.
    needed = _WRITE_SCOPES if facts.scopes and not reading else ()
    return minimum_refusal(facts, account=account, needed=needed)
