from dataclasses import dataclass
from datetime import UTC, date, datetime
from urllib.parse import quote

import httpx

from teatree.forge_client.pool import api as pooled_http
from teatree.forge_client.pool.pool import retrying_connects
from teatree.seam_default import overlay_settings

FORGE_NAME = "GitLab"
ON_BEHALF_SCOPE = "api"
_WRITE_SCOPES = ("write_repository",)
READ_SCOPES = ("read_repository", *_WRITE_SCOPES)
_TIMEOUT_SECONDS = 5.0
UNREADABLE_ERRORS = (httpx.HTTPError, KeyError, ValueError, TypeError)


def api_get(endpoint: str, token: str, *, api: str = "") -> httpx.Response:
    response = retrying_connects(
        lambda: pooled_http.get(
            f"{api or overlay_settings.GITLAB_URL}/{endpoint}",
            headers={"PRIVATE-TOKEN": token},
            timeout=_TIMEOUT_SECONDS,
        )
    )
    response.raise_for_status()
    return response


def raw_file(project: str, path: str, ref: str, token: str, *, api: str = "") -> str:
    endpoint = f"projects/{quote(project, safe='')}/repository/files/{quote(path, safe='')}/raw?ref={quote(ref)}"
    return api_get(endpoint, token, api=api).text


def project_visible(path: str, token: str, *, api: str = "") -> bool:
    try:
        api_get(f"projects/{quote(path, safe='')}", token, api=api)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == httpx.codes.NOT_FOUND:
            return False
        raise
    return True


def signed_in_user(token: str, *, api: str = "") -> tuple[int, str]:
    user = api_get("user", token, api=api).json()
    return int(user["id"]), str(user["username"])


def access_level(path: str, token: str, user_id: int, *, api: str = "") -> int:
    try:
        member = api_get(f"projects/{quote(path, safe='')}/members/all/{user_id}", token, api=api).json()
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code == httpx.codes.NOT_FOUND:
            return 0
        raise
    return int(member["access_level"])


@dataclass(frozen=True, slots=True)
class TokenFacts:
    scopes: frozenset[str]
    user_id: int
    account: str
    expires_on: date


def token_facts(token: str, *, api: str = "") -> TokenFacts:
    own = api_get("personal_access_tokens/self", token, api=api).json()
    user = api_get("user", token, api=api).json()
    expiry = date.fromisoformat(own["expires_at"])
    scopes = own["scopes"]
    if not isinstance(scopes, list) or not scopes or any(not isinstance(scope, str) for scope in scopes):
        raise ValueError
    if own.get("revoked") or own.get("active") is False or expiry <= datetime.now(UTC).date():
        raise ValueError
    if (
        not isinstance(own["user_id"], int)
        or own["user_id"] != user["id"]
        or not isinstance(user["username"], str)
        or not user["username"]
    ):
        raise ValueError
    return TokenFacts(frozenset(scopes), own["user_id"], user["username"].casefold(), expiry)


def minimum_refusal(facts: TokenFacts, *, account: str, needed: tuple[str, ...]) -> str:
    if facts.account != account.casefold():
        return f"it belongs to {facts.account}, not to {account}"
    if needed and facts.scopes.isdisjoint(needed):
        return f"its scopes are {', '.join(sorted(facts.scopes))}; it needs {' or '.join(needed)}"
    return ""


def token_class_refusal(facts: TokenFacts, *, account: str, reading: bool) -> str:
    return minimum_refusal(facts, account=account, needed=READ_SCOPES if reading else _WRITE_SCOPES)
