from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from unittest.mock import patch

import httpx
import pytest

from teatree.forge_identity.introspect import TokenFacts
from teatree.forge_identity.introspection import BY_FORGE, introspection_for

GITLAB = "https://gitlab.com/api/v4"
GITHUB = "https://api.github.com"
REPO = "example-owner/example-repo"
EXTRA_SCOPES = {
    "gitlab": frozenset({"api", "read_registry", "k8s_proxy", "read_user", "ai_features"}),
    "github": frozenset({"delete_repo", "admin:org", "workflow"}),
}
MINIMUM_SCOPE = {
    ("gitlab", False): "write_repository",
    ("gitlab", True): "read_repository",
    ("github", False): "repo",
    ("github", True): "public_repo",
}


@contextmanager
def answering(answers: dict[str, httpx.Response]) -> Iterator[None]:
    def get(url: str, **_kwargs: object) -> httpx.Response:
        answer = answers.get(url) or httpx.Response(404, json={"message": "Not Found"})
        answer.request = httpx.Request("GET", url)
        return answer

    with patch("teatree.forge_client.pool.api.get", side_effect=get):
        yield


@pytest.mark.parametrize(
    ("forge", "answers", "level"),
    [
        ("gitlab", {f"{GITLAB}/projects/example-owner%2Fexample-repo/members/all/7": {"access_level": 30}}, 30),
        ("gitlab", {}, 0),
        ("github", {f"{GITHUB}/repos/{REPO}": {"permissions": {"admin": True, "push": True, "pull": True}}}, 50),
        ("github", {f"{GITHUB}/repos/{REPO}": {"permissions": {"maintain": True, "push": True}}}, 40),
        ("github", {f"{GITHUB}/repos/{REPO}": {"permissions": {"admin": False, "push": True, "pull": True}}}, 30),
        ("github", {f"{GITHUB}/repos/{REPO}": {"permissions": {"triage": True, "pull": True}}}, 20),
        ("github", {f"{GITHUB}/repos/{REPO}": {"name": "example-repo"}}, 0),
        ("github", {}, 0),
    ],
)
def test_a_repository_role_reads_as_the_ladder_level(forge: str, answers: dict[str, object], level: int) -> None:
    with answering({url: httpx.Response(200, json=body) for url, body in answers.items()}):
        assert introspection_for(forge).access_level(REPO, "a-token", 7) == level


@pytest.mark.parametrize("forge", ["gitlab", "github"])
def test_the_signed_in_account_is_read_in_the_forge_s_own_shape(forge: str) -> None:
    user = {"id": 71, "username": "example-person"} if forge == "gitlab" else {"id": 71, "login": "example-person"}
    with answering({f"{GITLAB if forge == 'gitlab' else GITHUB}/user": httpx.Response(200, json=user)}):
        assert introspection_for(forge).signed_in_user("a-token") == (71, "example-person")


@pytest.mark.parametrize(
    ("headers", "scopes", "expires_on"),
    [
        ({"x-oauth-scopes": "repo, read:org"}, {"repo", "read:org"}, date.max),
        ({"github-authentication-token-expiration": "2099-03-01 10:00:00 UTC"}, set(), date(2099, 3, 1)),
    ],
)
def test_a_github_token_s_scopes_and_end_come_from_its_headers(
    headers: dict[str, str], scopes: set[str], expires_on: date
) -> None:
    user = httpx.Response(200, json={"id": 71, "login": "Example-Person"}, headers=headers)
    with answering({f"{GITHUB}/user": user}):
        facts = introspection_for("github").token_facts("a-token")

    assert facts == TokenFacts(frozenset(scopes), 71, "example-person", expires_on)


def test_an_expired_github_token_is_refused_as_unreadable() -> None:
    expired = {"github-authentication-token-expiration": "2020-01-01 00:00:00 UTC"}
    user = httpx.Response(200, json={"id": 1, "login": "x"}, headers=expired)
    with answering({f"{GITHUB}/user": user}), pytest.raises(ValueError):  # noqa: PT011 — any ValueError is unusable
        introspection_for("github").token_facts("a-token")


@pytest.mark.parametrize(
    ("scopes", "account", "reading", "refused"),
    [
        (set(), "example-person", False, ""),
        ({"repo"}, "example-person", False, ""),
        ({"read:user"}, "example-person", True, ""),
        ({"read:user"}, "example-person", False, "it needs repo or public_repo"),
        ({"repo"}, "someone-else", False, "it belongs to example-person"),
    ],
)
def test_a_github_token_class_is_judged_by_its_owner_and_scopes(
    scopes: set[str], account: str, *, reading: bool, refused: str
) -> None:
    facts = TokenFacts(frozenset(scopes), 71, "example-person", date.max)

    refusal = introspection_for("github").token_class_refusal(facts, account=account, reading=reading)

    assert (refused in refusal) if refused else refusal == ""


@pytest.mark.parametrize("forge", sorted(BY_FORGE))
@pytest.mark.parametrize("reading", [False, True])
def test_the_person_rung_accepts_a_login_with_scopes_above_the_minimum_on_every_forge(
    forge: str, *, reading: bool
) -> None:
    facts = TokenFacts(EXTRA_SCOPES[forge] | {MINIMUM_SCOPE[forge, reading]}, 71, "example-person", date.max)

    assert introspection_for(forge).token_class_refusal(facts, account="example-person", reading=reading) == ""


@pytest.mark.parametrize("forge", sorted(BY_FORGE))
def test_extra_scopes_never_stand_in_for_the_write_minimum(forge: str) -> None:
    facts = TokenFacts(EXTRA_SCOPES[forge], 71, "example-person", date.max)

    assert "it needs" in introspection_for(forge).token_class_refusal(facts, account="example-person", reading=False)
