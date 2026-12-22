"""Asks each service whether a pasted token works, without storing it; the value never reaches a log or the result."""

from collections.abc import Callable
from dataclasses import dataclass

import httpx

from teatree.backends.notion.client import API_URL as NOTION_API_URL
from teatree.backends.notion.client import DEFAULT_API_VERSION as NOTION_VERSION
from teatree.backends.notion.client import NotionClient
from teatree.backends.slack.endpoint import SLACK_API_URL, bearer_headers
from teatree.backends.slack.token_validation import USER_TOKEN_RE
from teatree.forge_identity.introspect import UNREADABLE_ERRORS
from teatree.forge_identity.introspection import introspection_for
from teatree.llm.rate_limits import RateLimitProbeError, read_api_key_status, read_rate_limits
from teatree.outlook import outlook
from teatree.user_secrets.guides import guide_for

_TIMEOUT_SECONDS = 10.0

type Body = dict[str, object]


@dataclass(frozen=True, slots=True)
class CheckResult:
    ok: bool
    who: str = ""
    detail: str = ""


def http_client() -> httpx.Client:
    return httpx.Client(timeout=_TIMEOUT_SECONDS)


def _refused(service: str, status: int) -> CheckResult:
    if status == httpx.codes.UNAUTHORIZED:
        return CheckResult(ok=False, detail=f"{service} answered HTTP 401: the token is wrong, expired or revoked")
    if status == httpx.codes.FORBIDDEN:
        return CheckResult(
            ok=False,
            detail=f"{service} answered HTTP 403: it knows the token but refuses this request; check the scopes",
        )
    return CheckResult(ok=False, detail=f"{service} answered HTTP {status}; try again later")


def _ask(service: str, request: httpx.Request) -> Body | CheckResult:
    try:
        with http_client() as client:
            response = client.send(request)
            answer = response.json() if response.status_code == httpx.codes.OK else None
    except (httpx.HTTPError, ValueError) as exc:
        return CheckResult(ok=False, detail=f"could not ask {service} ({type(exc).__name__})")
    if response.status_code != httpx.codes.OK:
        return _refused(service, response.status_code)
    return answer if isinstance(answer, dict) else {}


def _slack(value: str, _handle: str) -> CheckResult:
    if not USER_TOKEN_RE.match(value):
        guide = guide_for("slack")
        return CheckResult(ok=False, detail=f"this is not a {guide.title}: one starts with {guide.token_shape}")
    body = _ask("Slack", httpx.Request("POST", f"{SLACK_API_URL}/auth.test", headers=bearer_headers(value)))
    if isinstance(body, CheckResult):
        return body
    if not body.get("ok"):
        return CheckResult(ok=False, detail=f"Slack refused it: {body.get('error', 'no reason given')}")
    return CheckResult(ok=True, who=f"{body.get('user', '')} on {body.get('team', '')}")


def _notion(value: str, _handle: str) -> CheckResult:
    headers = {**bearer_headers(value), "Notion-Version": NOTION_VERSION}
    body = _ask("Notion", httpx.Request("GET", f"{NOTION_API_URL}/users/me", headers=headers))
    if isinstance(body, CheckResult):
        return body
    workspace = NotionClient.workspace_name(body)
    return CheckResult(ok=True, who=f"{body.get('name', '')}" + (f" on {workspace}" if workspace else ""))


def _forge_token(forge: str) -> Callable[[str, str], CheckResult]:
    asked = introspection_for(forge)

    def checked(value: str, handle: str) -> CheckResult:
        try:
            facts = asked.token_facts(value)
        except httpx.HTTPStatusError as exc:
            return _refused(asked.FORGE_NAME, exc.response.status_code)
        except UNREADABLE_ERRORS as exc:
            return CheckResult(
                ok=False,
                detail=f"{asked.FORGE_NAME} did not confirm an active, unexpired personal token ({type(exc).__name__})",
            )
        # The secret is named by the registry handle; a GitHub login is matched to the person by the identity ladder.
        account = handle if forge == "gitlab" else facts.account
        if refusal := asked.token_class_refusal(facts, account=account, reading=False):
            return CheckResult(ok=False, detail=refusal)
        return CheckResult(ok=True, who=facts.account)

    return checked


def _claude(value: str, _handle: str) -> CheckResult:
    try:
        read_rate_limits(value, is_oauth=True)
    except RateLimitProbeError as exc:
        return CheckResult(ok=False, detail=f"Anthropic did not accept it ({exc})")
    return CheckResult(ok=True)


def _anthropic(value: str, _handle: str) -> CheckResult:
    try:
        status = read_api_key_status(value)
    except RateLimitProbeError as exc:
        return CheckResult(ok=False, detail=f"Anthropic did not accept it ({exc})")
    if status.out_of_credits:
        return CheckResult(ok=False, detail="Anthropic knows the key, but its organization has no credit left")
    return CheckResult(ok=True)


def _microsoft(value: str, _handle: str) -> CheckResult:
    try:
        credentials = outlook.load_credentials()
        who = outlook.Mailbox(
            credentials, outlook.http_client(), outlook.PersonalConnection(value, lambda _rotated: None)
        ).whoami()
    except outlook.OutlookReadError as exc:
        return CheckResult(ok=False, detail=str(exc))
    return CheckResult(ok=True, who=who)


CHECKS: dict[str, Callable[[str, str], CheckResult]] = {
    "slack": _slack,
    "gitlab": _forge_token("gitlab"),
    "github": _forge_token("github"),
    "notion": _notion,
    "microsoft": _microsoft,
    "anthropic": _anthropic,
    "claude": _claude,
}


def check(kind: str, value: str, *, handle: str) -> CheckResult:
    return CHECKS[kind](value, handle)
