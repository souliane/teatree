"""The App opens and edits the factory's pull requests where its owner confirmed it, under a token minted for that."""

import os
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.http import HttpResponse
from django.test import TestCase, override_settings

from teatree.backends.github.app_auth import InstallationTokens
from teatree.core.models import GitHubAppInstallation
from teatree.deployment_mode import MODE_SETTING
from teatree.forge_identity.routing import worker_route
from teatree.forge_writer.github_app_tokens import APP_ACCOUNT, AppPullRequestTokens
from teatree.forge_writer.guard import LedgerGuard
from teatree.forge_writer.ledger import Ledger
from teatree.forge_writer.limits import WriteLimits
from teatree.forge_writer.policy import Admitted, PolicyRefusalError, admit, app_payload
from teatree.forge_writer.relay import ForgeWriterRelay
from teatree.forge_writer.transport import NoWriteTokenError
from teatree.forge_writes.request import classify
from teatree.secret_store.factory_secrets import MOUNT_DIR_SETTING
from teatree.secret_store.secret_registry import GITHUB_APP_KEY
from teatree.utils.forge import GITHUB_API_URL
from tests._declared_repos import declaring, entry
from tests._forge_writer_kit import MIDDLEWARE, ROOT_URLCONF
from tests._github_api_fake import FakeGitHub

REPO = "example-owner/example-repo"
REPO_ID = 900003
MOVED = "example-owner/renamed-repo"


@pytest.mark.parametrize(
    ("method", "endpoint", "kind"),
    [("POST", f"repos/{REPO}/pulls", "mr_create"), ("PATCH", f"repos/{REPO}/pulls/7", "mr_edit")],
)
def test_the_writer_takes_the_app_s_pull_request_writes_and_no_other_github_write(
    method: str, endpoint: str, kind: str
) -> None:
    assert admit(method, endpoint, allow_user=True, allow_app=True) == Admitted(
        kind, REPO, endpoint.split("/", 3)[3], "app"
    )
    with pytest.raises(PolicyRefusalError):
        admit(method, endpoint, allow_user=True)
    with pytest.raises(PolicyRefusalError):
        admit("POST", f"repos/{REPO}/issues/7/comments", allow_user=True, allow_app=True)


@pytest.mark.parametrize(
    ("kind", "payload", "outcome"),
    [
        ("mr_create", {"title": "t", "head": "feature", "base": "main", "body": "b", "draft": True}, "taken"),
        ("mr_create", {"title": "t", "head": "feature"}, "refused"),
        ("mr_create", {"title": "t", "head": "feature", "base": "main", "maintainer_can_modify": True}, "refused"),
        ("mr_edit", {"title": "t", "body": "b"}, "taken"),
        ("mr_edit", {"state": "closed"}, "refused"),
    ],
    ids=["open", "no-base", "another-field", "edit-text", "close"],
)
def test_the_app_writes_a_pull_request_s_text_and_branches_and_nothing_else(
    kind: str, payload: dict[str, object], outcome: str
) -> None:
    admitted = Admitted(kind, REPO, "pulls", "app")
    if outcome == "taken":
        assert app_payload(admitted, payload) == payload
    else:
        with pytest.raises(ValueError, match="pull request"):
            app_payload(admitted, payload)


class AppTokensTestCase(TestCase):
    def setUp(self) -> None:
        secrets = Path(self.enterContext(tempfile.TemporaryDirectory()))
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        pem = key.private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()
        ).decode()
        (secrets / GITHUB_APP_KEY.ids.cluster).write_text(pem, encoding="utf-8")
        self.enterContext(patch.dict(os.environ, {MOUNT_DIR_SETTING: str(secrets)}))
        self.installation = GitHubAppInstallation.objects.observed(
            app_id=900001, installation_id=900002, account_login="example-owner"
        )
        self.installation.add_pending([REPO_ID])
        self.fake = FakeGitHub(bearer=None)
        expires = (datetime.now(UTC) + timedelta(hours=1)).isoformat()
        minted = {"token": "an-invented-app-token", "expires_at": expires, "permissions": {"pull_requests": "write"}}
        self.fake.answer("POST", "/app/installations/900002/access_tokens", minted, status=201)
        self.fake.answer("GET", f"/repos/{REPO}", {"id": REPO_ID, "full_name": REPO})
        self.enterContext(self.fake.serving())
        self.tokens = AppPullRequestTokens(InstallationTokens())


class TestTheAppsTokenIsForOneConfirmedRepository(AppTokensTestCase):
    def test_a_confirmed_repository_gets_a_token_narrowed_to_it_and_to_pull_requests(self) -> None:
        self.installation.confirm([REPO_ID], reported_by_github=[REPO_ID])

        assert self.tokens.token_for(REPO) == "an-invented-app-token"
        minted = next(request for request in self.fake.requests if request.method == "POST")
        assert minted.content == b'{"repositories":["example-repo"],"permissions":{"pull_requests":"write"}}'
        assert self.tokens.label() == APP_ACCOUNT

    def test_a_personal_instance_gets_the_token_of_a_confirmed_repository_as_a_company_one_does(self) -> None:
        self.installation.confirm([REPO_ID], reported_by_github=[REPO_ID])

        with patch.dict(os.environ, {MODE_SETTING: "personal"}):
            assert self.tokens.token_for(REPO) == "an-invented-app-token"

    def test_a_repository_its_owner_did_not_confirm_gets_no_token_and_a_named_refusal(self) -> None:
        assert self.tokens.token_for(REPO) == ""
        assert self.tokens.refusal_reason(REPO) == f"{REPO} is not a repository its owner confirmed for the GitHub App"

    def test_an_owner_with_no_active_installation_gets_no_token(self) -> None:
        self.installation.suspend()

        assert self.tokens.token_for(REPO) == ""
        assert "no active installation on example-owner" in self.tokens.refusal_reason(REPO)


@override_settings(ROOT_URLCONF=ROOT_URLCONF, MIDDLEWARE=MIDDLEWARE)
class TestTheWriterUsesTheAppsRepository(AppTokensTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.installation.confirm([REPO_ID], reported_by_github=[REPO_ID])
        self.enterContext(declaring([entry("renamed", MOVED, forge="github")]))
        directory = Path(self.enterContext(tempfile.TemporaryDirectory()))
        guard = LedgerGuard(Ledger(directory / "ledger.db"), WriteLimits(), web_base="https://github.com")
        self.enterContext(patch("teatree.forge_writer.views.write_guard", return_value=guard))
        self.enterContext(patch("teatree.forge_writer.views.APP_PULL_REQUEST_TOKENS", self.tokens))
        self.sent: list[str] = []
        self.enterContext(patch("teatree.forge_writer.transport.pooled_http.request", self._send))

    def _send(self, method: str, url: str, **_kwargs: object) -> httpx.Response:
        self.sent.append(f"{method} {url}")
        return httpx.Response(201, json={"number": 7, "html_url": f"https://github.com/{MOVED}/pull/7"})

    def _create(self) -> HttpResponse:
        return self.client.post(
            "/v1/write",
            {
                "method": "POST",
                "endpoint": f"repos/{REPO}/pulls",
                "payload": {"title": "Title", "head": "topic", "base": "main"},
            },
            content_type="application/json",
        )

    def test_the_writer_does_not_send_to_a_renamed_closed_repository(self) -> None:
        self.fake.answer("GET", f"/repos/{REPO}", {"id": REPO_ID, "full_name": MOVED})
        with declaring([entry("repo", MOVED, closed=True)]):
            assert self._create().status_code == 403
        assert self.sent == []

    def test_the_writer_does_not_send_when_the_repository_has_no_confirmed_name(self) -> None:
        self.fake.answer("GET", f"/repos/{REPO}", {"id": REPO_ID})
        assert self._create().status_code == 403
        assert self.sent == []

    def test_the_writer_sends_to_the_canonical_name_from_the_token_lookup(self) -> None:
        self.fake.answer("GET", f"/repos/{REPO}", {"id": REPO_ID, "full_name": MOVED})
        assert self._create().status_code == 200
        assert self.sent == [f"POST {GITHUB_API_URL}/repos/{MOVED}/pulls"]

    def test_the_relay_reaches_the_writers_app_lane(self) -> None:
        self.fake.answer("GET", f"/repos/{REPO}", {"id": REPO_ID, "full_name": MOVED})

        def through_writer(body: dict[str, object]) -> httpx.Response:
            answer = self.client.post("/v1/write", body, content_type="application/json")
            return httpx.Response(answer.status_code, content=answer.content)

        with patch.object(ForgeWriterRelay, "_post", side_effect=through_writer):
            response = ForgeWriterRelay("/fixture/writer.sock").send(
                "POST", f"repos/{REPO}/pulls", {"title": "Title", "head": "topic", "base": "main"}
            )
        assert response.status_code == 201
        assert str(response.request.url) == f"{GITHUB_API_URL}/repos/{REPO}/pulls"
        assert self.sent == [f"POST {GITHUB_API_URL}/repos/{MOVED}/pulls"]


class TestTheAppEditsOnlyItsOwnPullRequests(AppTokensTestCase):
    def test_an_edit_goes_only_to_a_pull_request_the_app_s_own_bot_opened(self) -> None:
        self.installation.confirm([REPO_ID], reported_by_github=[REPO_ID])
        self.fake.answer("GET", "/app", {"slug": "example-factory"})
        edit = Admitted("mr_edit", REPO, "pulls/7", "app")
        cases = {
            "the bot's own": ({"user": {"login": "example-factory[bot]", "type": "Bot"}}, 200, ""),
            "a colleague's": (
                {"user": {"login": "a-colleague", "type": "User"}},
                200,
                "only a pull request its own bot",
            ),
            "a person named like the bot": (
                {"user": {"login": "example-factory[bot]", "type": "User"}},
                200,
                "own bot",
            ),
            "unreadable": ({"message": "Not Found"}, 404, "could not be read"),
        }
        for name, (pull, status, refused) in cases.items():
            with self.subTest(name):
                self.fake.answer("GET", f"/repos/{REPO}/pulls/7", pull, status=status)
                if refused:
                    with pytest.raises(NoWriteTokenError, match=refused):
                        self.tokens.prepare(edit, "PATCH", {"title": "t"})
                else:
                    assert self.tokens.prepare(edit, "PATCH", {"title": "t"}) == {"title": "t"}

    def test_a_repository_s_name_in_any_case_is_one_project_key(self) -> None:
        keys = {self.tokens.path_for(ref) for ref in (REPO, "Example-Owner/Example-Repo", "EXAMPLE-OWNER/example-repo")}

        assert keys == {REPO}


class TestTheWorkerSendsTheAppsPullRequestsToTheWriter(TestCase):
    def setUp(self) -> None:
        installation = GitHubAppInstallation.objects.observed(
            app_id=900001, installation_id=900002, account_login="example-owner"
        )
        installation.add_pending([REPO_ID])
        installation.confirm([REPO_ID], reported_by_github=[REPO_ID])
        self.create = classify("POST", f"repos/{REPO}/pulls", forge="github")

    def test_where_the_app_is_installed_its_pull_request_goes_to_the_writer_or_is_refused_never_sent_as_anyone(
        self,
    ) -> None:
        with patch("teatree.forge_identity.routing.ForgeWriterRelay.for_venue", return_value="the-writer"):
            route = worker_route(GITHUB_API_URL, self.create)
        assert (route.relay, route.refusal, route.identity.account if route.identity else "") == (
            "the-writer",
            "",
            APP_ACCOUNT,
        )

        with patch("teatree.forge_identity.routing.ForgeWriterRelay.for_venue", return_value=None):
            route = worker_route(GITHUB_API_URL, self.create)
        assert route.relay is None
        assert "the forge writer is out of reach" in route.refusal

    def test_where_the_app_is_not_installed_the_pull_request_is_the_worker_s_own(self) -> None:
        elsewhere = classify("POST", "repos/another-owner/another-repo/pulls", forge="github")

        route = worker_route(GITHUB_API_URL, elsewhere)

        assert (route.relay, route.refusal) == (None, "")
