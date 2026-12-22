"""Signing in through GitHub: its authorize and token addresses, its user endpoint, and an App's expiring user tokens.

The forge is answered in memory at the pooled session seam; the app, the people and every token are invented.
"""

import base64
from dataclasses import dataclass, field
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

import httpx
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone

from teatree.core.models import ConfigSetting, OperatorGrant, OperatorIdentity
from teatree.core.models.operator_grant import OperatorGrantTokens
from teatree.core.operator_auth.operator_oauth import revoke_operator_grant
from teatree.core.operator_auth.sign_in_forges import sign_in_forges

_TOKEN_URL = "https://github.com/login/oauth/access_token"
_USER_URL = "https://api.github.com/user"
_GRANT_URL = "https://api.github.com/applications/github-client/grant"
_APP_TOKENS = {
    "access_token": "access-secret",
    "refresh_token": "refresh-secret",
    "expires_in": 28800,
    "refresh_token_expires_in": 15897600,
    "scope": "",
}
_GITHUB_APP = {
    "client_id": "github-client",
    "client_secret_pass_key": "github/oauth-app",
    "redirect_uri": "https://factory.example/login/oauth/github/callback/",
}
_GITLAB_APP = {
    "client_id": "gitlab-client",
    "client_secret_pass_key": "gitlab/oauth-app",
    "redirect_uri": "https://factory.example/login/oauth/gitlab/callback/",
}


@dataclass
class RecordingForge:
    answers: dict[tuple[str, str], httpx.Response] = field(default_factory=dict)
    sent: list[tuple[str, str, object, dict[str, str]]] = field(default_factory=list)

    def answer(self, method: str, url: str, status: int, payload: object = None) -> None:
        self.answers[method, url] = httpx.Response(status, json=payload, request=httpx.Request(method, url))

    def request(
        self, method: str, url: str, *, payload: object, headers: dict[str, str], timeout: float
    ) -> httpx.Response:
        self.sent.append((method, url, payload, headers))
        return self.answers[method, url]

    def get(self, url: str, *, headers: dict[str, str], timeout: float) -> httpx.Response:
        return self.request("GET", url, payload=None, headers=headers, timeout=timeout)


class GitHubSignInTestCase(TestCase):
    def setUp(self) -> None:
        self.forge = RecordingForge()
        self.enterContext(patch("teatree.core.operator_auth.operator_oauth.client_for_url", return_value=self.forge))
        self.enterContext(patch("teatree.core.operator_auth.operator_oauth.read_pass", return_value="app-secret"))
        ConfigSetting.objects.create(scope="", key="operator_oauth_apps", value={"github": _GITHUB_APP})

    @staticmethod
    def _invited(handle: str, external_id: str) -> object:
        user = get_user_model().objects.create_superuser(f"github:{external_id}", email="", password=None)
        OperatorIdentity.objects.create(user=user, platform="github", handle=handle, external_id=external_id)
        return user

    def _state(self, route: str) -> tuple[str, dict[str, list[str]]]:
        location = urlsplit(self.client.get(f"/login/oauth/github/{route}/").headers["Location"])
        query = parse_qs(location.query)
        return f"{location.scheme}://{location.netloc}{location.path}", query

    def test_sign_in_and_approval_consent_start_at_github_s_authorize_page_and_only_consent_asks_a_scope(self) -> None:
        self.client.force_login(self._invited("example-person", "41"))

        for route, scope in (("start", None), ("approvals", ["read:user"])):
            with self.subTest(route=route):
                authorize, query = self._state(route)

                assert authorize == "https://github.com/login/oauth/authorize"
                assert (query.get("scope"), query["code_challenge_method"]) == (scope, ["S256"])

    def test_a_person_invited_by_their_github_id_signs_in_without_any_grant_being_stored(self) -> None:
        user = self._invited("example-person", "41")
        self.forge.answer("POST", _TOKEN_URL, 200, _APP_TOKENS)
        self.forge.answer("GET", _USER_URL, 200, {"id": 41, "login": "Example-Person"})
        _, query = self._state("start")

        callback = self.client.get("/login/oauth/github/callback/", {"code": "code", "state": query["state"][0]})

        assert (callback.status_code, self.client.session["_auth_user_id"]) == (302, str(user.pk))
        assert not OperatorGrant.objects.exists()
        token_call, profile_call = self.forge.sent
        assert (token_call[0], token_call[1]) == ("POST", _TOKEN_URL)
        assert parse_qs(str(token_call[2]))["code_verifier"]
        assert (profile_call[1], profile_call[3]["Authorization"]) == (_USER_URL, "Bearer access-secret")

    def test_approval_consent_stores_an_app_s_expiring_user_token_and_its_refresh_token(self) -> None:
        user = self._invited("example-person", "41")
        self.client.force_login(user)
        self.forge.answer("POST", _TOKEN_URL, 200, _APP_TOKENS)
        self.forge.answer("GET", _USER_URL, 200, {"id": 41, "login": "example-person"})
        _, query = self._state("approvals")

        self.client.get("/login/oauth/github/callback/", {"code": "code", "state": query["state"][0]})

        grant = OperatorGrant.objects.get(user=user, forge="github")
        assert grant.reveal().refresh_token == "refresh-secret"
        assert grant.refresh_expires_at is not None
        assert grant.refresh_expires_at > timezone.now() + timedelta(days=180)

    def test_approval_consent_from_a_token_that_never_expires_stores_nothing_and_names_the_github_app(self) -> None:
        user = self._invited("example-person", "41")
        self.client.force_login(user)
        self.forge.answer("POST", _TOKEN_URL, 200, {"access_token": "access-secret", "scope": "read:user"})
        self.forge.answer("GET", _USER_URL, 200, {"id": 41, "login": "example-person"})
        _, query = self._state("approvals")

        response = self.client.get("/login/oauth/github/callback/", {"code": "code", "state": query["state"][0]})

        assert response.status_code == 403
        assert b"a GitHub App whose user tokens expire" in response.content
        assert not OperatorGrant.objects.exists()

    def test_logout_takes_the_grant_back_as_the_app_and_deletes_it_once_github_refuses_the_token(self) -> None:
        user = self._invited("example-person", "41")
        tokens = OperatorGrantTokens(
            access_token="access-secret", refresh_token="refresh-secret", expires_at=timezone.now() + timedelta(hours=1)
        )
        OperatorGrant.objects.store(user=user, forge="github", tokens=tokens)
        self.forge.answer("DELETE", _GRANT_URL, 204)
        self.forge.answer("GET", _USER_URL, 401, {"message": "Bad credentials"})

        revoke_operator_grant(user, "github")

        assert not OperatorGrant.objects.exists()
        method, url, payload, headers = self.forge.sent[0]
        assert (method, url, payload) == ("DELETE", _GRANT_URL, {"access_token": "access-secret"})
        assert headers["Authorization"] == "Basic " + base64.b64encode(b"github-client:app-secret").decode()

    def test_the_sign_in_page_offers_each_forge_with_an_app_and_no_other(self) -> None:
        rows = [
            ({"github": _GITHUB_APP}, ["github"]),
            ({"github": _GITHUB_APP, "gitlab": _GITLAB_APP}, ["github", "gitlab"]),
            ({}, []),
            ({"bitbucket": _GITHUB_APP}, []),
        ]
        for apps, offered in rows:
            with self.subTest(apps=sorted(apps)):
                ConfigSetting.objects.filter(key="operator_oauth_apps").update(value=apps)

                page = self.client.get("/login/").content.decode()

                assert sign_in_forges() == offered
                assert [forge for forge in ("github", "gitlab") if f"/login/oauth/{forge}/start/" in page] == offered


class TestAGitLabSignInOnAnInstanceThatWorksOnGitHub(GitHubSignInTestCase):
    def _signs_in(self, code_host: str, external_id: str) -> bool:
        """Whether GitLab's account 7 named ``ada`` gets in as the person the registry keys as ``gitlab:ada``."""
        user = get_user_model().objects.create_superuser("ada", email="", password=None)
        OperatorIdentity.objects.create(user=user, platform="gitlab", handle="ada", external_id=external_id)
        ConfigSetting.objects.filter(key="operator_oauth_apps").update(value={"gitlab": _GITLAB_APP})
        self.forge.answer("POST", "https://gitlab.com/oauth/token", 200, {"access_token": "access-secret"})
        self.forge.answer("GET", "https://gitlab.com/api/v4/user", 200, {"id": 7, "username": "ada"})
        overlay = SimpleNamespace(config=SimpleNamespace(code_host=code_host))
        location = urlsplit(self.client.get("/login/oauth/gitlab/start/").headers["Location"])
        state = parse_qs(location.query)["state"][0]
        with patch("teatree.core.operator_auth.sign_in_forges.get_overlay", return_value=overlay):
            self.client.get("/login/oauth/gitlab/callback/", {"code": "code", "state": state})
        return self.client.session.get("_auth_user_id") == str(user.pk)

    def test_the_registry_s_name_for_a_person_does_not_admit_the_gitlab_account_of_that_name(self) -> None:
        assert not self._signs_in("github", external_id="")

    def test_a_gitlab_account_an_admin_wrote_down_by_its_id_gets_in(self) -> None:
        assert self._signs_in("github", external_id="7")

    def test_where_gitlab_is_the_instance_s_forge_the_name_is_enough_the_first_time(self) -> None:
        assert self._signs_in("gitlab", external_id="")
