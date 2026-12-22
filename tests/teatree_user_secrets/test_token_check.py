import logging
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from unittest.mock import patch

import httpx
import pytest

from teatree.secret_store.user_secret_ids import USER_KINDS
from teatree.user_secrets import token_check
from teatree.user_secrets.token_check import CheckResult, check

HANDLE = "amy"
TOKENS = {
    "slack": "xoxp-1-canary-slack",
    "gitlab": "glpat-canary-gitlab",
    "github": "github_pat_canary_github",
    "notion": "ntn_canary_notion",
    "anthropic": "sk-ant-api03-canary",
    "claude": "sk-ant-oat01-canary",
}
GIT_SCOPES = ["read_api", "read_repository", "write_repository"]
UNIFIED = {"anthropic-ratelimit-unified-status": "allowed"}

type Answer = Callable[[httpx.Request], httpx.Response]


def _gitlab_answer(*, scopes: list[str] = GIT_SCOPES, username: str = HANDLE, status: int = 200) -> Answer:
    expiry = (datetime.now(UTC).date() + timedelta(days=30)).isoformat()
    own = {"scopes": scopes, "expires_at": expiry, "user_id": 7, "active": True, "revoked": False}

    def answer(request: httpx.Request) -> httpx.Response:
        body = own if request.url.path.endswith("/personal_access_tokens/self") else {"id": 7, "username": username}
        return httpx.Response(status, json=body, request=request)

    return answer


@contextmanager
def _services(answer: Answer) -> Iterator[list[httpx.Request]]:
    seen: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return answer(request)

    def forge_get(url: str, **kwargs: object) -> httpx.Response:
        return handle(httpx.Request("GET", url, headers=kwargs.get("headers")))

    def anthropic_post(url: str, **kwargs: object) -> httpx.Response:
        return handle(httpx.Request("POST", url, headers=kwargs.get("headers"), json=kwargs.get("json")))

    with (
        patch.object(
            token_check, "http_client", side_effect=lambda: httpx.Client(transport=httpx.MockTransport(handle))
        ),
        patch("teatree.forge_client.pool.api.get", side_effect=forge_get),
        patch("teatree.llm.rate_limits.httpx.post", side_effect=anthropic_post),
    ):
        yield seen


def _status(code: int, body: dict[str, object] | None = None, headers: dict[str, str] | None = None) -> Answer:
    return lambda request: httpx.Response(code, json=body or {}, headers=headers, request=request)


ACCEPTING: dict[str, Answer] = {
    "slack": _status(200, {"ok": True, "user": "jane", "team": "Example"}),
    "gitlab": _gitlab_answer(),
    "github": _status(200, {"id": 7, "login": "amy-on-github"}, {"x-oauth-scopes": "repo"}),
    "notion": _status(200, {"object": "user", "name": "Jane's reader", "bot": {"workspace_name": "Example"}}),
    "anthropic": _status(200),
    "claude": _status(200, headers=UNIFIED),
}
EXPECTED_WHO = {
    "slack": "jane on Example",
    "gitlab": HANDLE,
    "github": "amy-on-github",
    "notion": "Jane's reader on Example",
}


def _check(kind: str, answer: Answer, *, handle: str = HANDLE) -> tuple[CheckResult, list[httpx.Request]]:
    with _services(answer) as seen:
        return check(kind, TOKENS[kind], handle=handle), seen


def test_every_user_kind_has_a_check() -> None:
    assert set(token_check.CHECKS) == set(USER_KINDS)


@pytest.mark.parametrize("kind", TOKENS)
def test_a_token_the_service_accepts_works_and_names_who_it_is(kind: str) -> None:
    result, _ = _check(kind, ACCEPTING[kind])

    assert result == CheckResult(ok=True, who=EXPECTED_WHO.get(kind, ""))


@pytest.mark.parametrize(
    ("kind", "calls", "header", "expected"),
    [
        ("slack", [("POST", "https://slack.com/api/auth.test")], "authorization", "Bearer xoxp-1-canary-slack"),
        (
            "gitlab",
            [
                ("GET", "https://gitlab.com/api/v4/personal_access_tokens/self"),
                ("GET", "https://gitlab.com/api/v4/user"),
            ],
            "private-token",
            "glpat-canary-gitlab",
        ),
        ("github", [("GET", "https://api.github.com/user")], "authorization", "Bearer github_pat_canary_github"),
        ("notion", [("GET", "https://api.notion.com/v1/users/me")], "authorization", "Bearer ntn_canary_notion"),
        ("anthropic", [("POST", "https://api.anthropic.com/v1/messages")], "x-api-key", "sk-ant-api03-canary"),
        ("claude", [("POST", "https://api.anthropic.com/v1/messages")], "authorization", "Bearer sk-ant-oat01-canary"),
    ],
)
def test_each_kind_asks_its_own_service_with_its_own_credential_header(
    kind: str, calls: list[tuple[str, str]], header: str, expected: str
) -> None:
    _, seen = _check(kind, ACCEPTING[kind])

    assert [(request.method, str(request.url)) for request in seen] == calls
    assert {request.headers[header] for request in seen} == {expected}


def test_a_claude_login_is_sent_with_the_oauth_beta_and_a_notion_secret_with_the_api_version() -> None:
    _, claude = _check("claude", ACCEPTING["claude"])
    _, notion = _check("notion", ACCEPTING["notion"])

    assert claude[0].headers["anthropic-beta"] == "oauth-2025-04-20"
    assert "x-api-key" not in claude[0].headers
    assert notion[0].headers["notion-version"]


@pytest.mark.parametrize(
    "scopes",
    [
        GIT_SCOPES,
        ["api", *GIT_SCOPES],
        ["api", "write_repository"],
        ["write_repository", "read_registry", "k8s_proxy", "read_user", "ai_features"],
    ],
)
def test_a_gitlab_token_with_the_write_minimum_works_whatever_else_it_holds(scopes: list[str]) -> None:
    result, _ = _check("gitlab", _gitlab_answer(scopes=scopes))

    assert result == CheckResult(ok=True, who=HANDLE)


def test_a_gitlab_handle_written_with_capitals_matches_its_own_token() -> None:
    result, _ = _check("gitlab", _gitlab_answer(username=HANDLE), handle="Amy")

    assert result == CheckResult(ok=True, who=HANDLE)


@pytest.mark.parametrize(
    ("answer", "phrase"),
    [
        (_gitlab_answer(scopes=["read_api", "read_repository"]), "it needs write_repository"),
        (_gitlab_answer(username="bob"), "it belongs to bob, not to amy"),
    ],
)
def test_a_gitlab_token_the_write_ladder_refuses_does_not_work(answer: Answer, phrase: str) -> None:
    result, _ = _check("gitlab", answer)

    assert not result.ok
    assert phrase in result.detail


@pytest.mark.parametrize("kind", ["slack", "notion", "gitlab", "github"])
@pytest.mark.parametrize(("code", "phrase"), [(401, "wrong, expired or revoked"), (403, "refuses this request")])
def test_a_refused_token_does_not_work_and_says_why(kind: str, code: int, phrase: str) -> None:
    result, _ = _check(kind, _status(code))

    assert not result.ok
    assert phrase in result.detail
    assert str(code) in result.detail


@pytest.mark.parametrize("kind", ["anthropic", "claude"])
@pytest.mark.parametrize("code", [401, 403, 500])
def test_an_anthropic_refusal_does_not_work_and_names_the_status(kind: str, code: int) -> None:
    result, _ = _check(kind, _status(code))

    assert not result.ok
    assert str(code) in result.detail


def test_an_api_key_whose_organization_has_no_credit_does_not_work() -> None:
    result, _ = _check("anthropic", _status(400, {"error": {"message": "Your credit balance is too low"}}))

    assert not result.ok
    assert "no credit" in result.detail


def test_slack_answers_200_with_ok_false_for_a_dead_token_and_that_does_not_work() -> None:
    result, _ = _check("slack", _status(200, {"ok": False, "error": "invalid_auth"}))

    assert not result.ok
    assert "invalid_auth" in result.detail


def test_a_slack_bot_token_is_refused_before_any_call() -> None:
    with _services(_status(200)) as seen:
        result = check("slack", "xoxb-1-bot-canary", handle=HANDLE)

    assert not result.ok
    assert "xoxp-" in result.detail
    assert seen == []


@pytest.mark.parametrize("kind", TOKENS)
def test_an_unreachable_service_does_not_work_and_names_only_the_error_class(kind: str) -> None:
    def unreachable(request: httpx.Request) -> httpx.Response:
        msg = f"cannot reach {request.url} {TOKENS[kind]}"
        raise httpx.ConnectError(msg, request=request)

    result, _ = _check(kind, unreachable)

    assert not result.ok
    assert "ConnectError" in result.detail
    assert TOKENS[kind] not in result.detail


def test_an_unexpected_answer_does_not_work() -> None:
    result, _ = _check("notion", _status(502))

    assert not result.ok
    assert "502" in result.detail


@pytest.mark.parametrize("kind", TOKENS)
@pytest.mark.parametrize("code", [200, 401, 403, 500])
def test_the_value_appears_neither_in_the_result_nor_in_any_log_record(
    kind: str, code: int, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        result, _ = _check(kind, ACCEPTING[kind] if code == 200 else _status(code))

    assert TOKENS[kind] not in f"{result.who} {result.detail}"
    assert all(TOKENS[kind] not in record.getMessage() for record in caplog.records)


def test_an_unknown_kind_is_refused() -> None:
    with pytest.raises(KeyError):
        check("bitbucket", "canary", handle=HANDLE)
