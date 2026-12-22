"""A person signs in with GitHub: known by the account's id, let in by invitation only, asked for nothing else."""

from urllib.parse import parse_qs, urlsplit

from django.contrib.auth import get_user_model
from django.contrib.sessions.models import Session
from django.test import Client, TestCase

from teatree.core.models import ConfigSetting, OperatorGrant, OperatorIdentity
from teatree.core.operator_auth.operator_login import create_local_login_link
from teatree.utils.secrets import write_pass
from tests._github_sign_in_fake import Account, SignInGitHub

_ORIGIN = "https://factory.example"
_CALLBACK = f"{_ORIGIN}/login/oauth/github/callback/"
_ADA = Account("Ada", 41)
_START = "/login/oauth/github/start/"


class GitHubSignInCase(TestCase):
    def setUp(self) -> None:
        self.github = self.enterContext(SignInGitHub().serving())
        self.github.register("client", "app-secret", _CALLBACK)
        write_pass("github/by-hand", "app-secret")
        app = {"client_id": "client", "client_secret_pass_key": "github/by-hand", "redirect_uri": _CALLBACK}
        ConfigSetting.objects.create(scope="", key="operator_oauth_apps", value={"github": app})
        self.ada = get_user_model().objects.create_superuser("ada", email="", password=None)
        self.identity = OperatorIdentity.objects.create(user=self.ada, platform="github", handle="ada")

    def sign_in(self, account: Account, *, browser: Client | None = None) -> object:
        browser = browser or self.client
        back = self.github.authorize(browser.get(_START).headers["Location"], account)
        return browser.get(back.removeprefix(_ORIGIN))

    def signed_in_user(self, browser: Client | None = None) -> str | None:
        return (browser or self.client).session.get("_auth_user_id")


class TestWhoIsLetIn(GitHubSignInCase):
    def test_the_first_sign_in_matches_the_login_and_the_account_is_known_by_its_id_from_then_on(self) -> None:
        assert self.sign_in(_ADA).status_code == 302
        self.identity.refresh_from_db()
        assert (self.signed_in_user(), self.identity.external_id) == (str(self.ada.pk), "41")

        renamed, successor = Client(), Client()
        assert self.sign_in(Account("ada-lovelace", 41), browser=renamed).status_code == 302
        refused = self.sign_in(Account("ada", 99), browser=successor)

        assert self.signed_in_user(renamed) == str(self.ada.pk)
        assert (refused.status_code, self.signed_in_user(successor)) == (403, None)

    def test_an_uninvited_account_is_turned_away_with_a_sentence_and_leaves_nothing_behind(self) -> None:
        response = self.sign_in(Account("mallory", 66))

        assert response.status_code == 403
        assert "GitHub account mallory has no invitation here. Ask an administrator" in response.content.decode()
        assert self.signed_in_user() is None
        assert get_user_model().objects.count() == 1
        assert list(OperatorIdentity.objects.values_list("handle", "external_id")) == [("ada", "")]


class TestWhatGitHubIsAsked(GitHubSignInCase):
    def test_no_scope_is_asked_for_and_no_token_is_kept(self) -> None:
        asked = parse_qs(urlsplit(self.client.get(_START).headers["Location"]).query)

        self.sign_in(_ADA)

        assert "scope" not in asked
        assert not OperatorGrant.objects.exists()
        assert "user-token" not in str(dict(self.client.session))
        assert [str(request.url) for request in self.github.requests] == [
            "https://github.com/login/oauth/access_token",
            "https://api.github.com/user",
        ]


class TestTheSession(GitHubSignInCase):
    def test_a_sign_in_starts_a_fresh_session_also_over_the_one_a_link_opened(self) -> None:
        self.client.get(create_local_login_link(self.ada))
        session = self.client.session
        session["left-over"] = "from before"
        session.save()
        before = session.session_key

        self.sign_in(_ADA)

        assert self.signed_in_user() == str(self.ada.pk)
        assert self.client.session.session_key != before
        assert "left-over" not in self.client.session
        assert not Session.objects.filter(session_key=before).exists()


class TestAnAnswerThatDoesNotFit(GitHubSignInCase):
    def test_an_answer_another_browser_asked_for_signs_nobody_in_and_asks_github_nothing(self) -> None:
        back = self.github.authorize(self.client.get(_START).headers["Location"], _ADA)
        other = Client()

        response = other.get(back.removeprefix(_ORIGIN))

        assert response.status_code == 403
        assert f"Sign in again at {_ORIGIN}/login/." in response.content.decode()
        assert (self.signed_in_user(other), self.github.requests) == (None, [])

    def test_a_person_who_says_no_on_github_reads_that_and_can_start_again(self) -> None:
        state = parse_qs(urlsplit(self.client.get(_START).headers["Location"]).query)["state"][0]

        response = self.client.get("/login/oauth/github/callback/", {"error": "access_denied", "state": state})

        body = response.content.decode()
        assert response.status_code == 400
        assert "GitHub did not sign you in (access_denied)" in body
        assert _START in body

    def test_an_outage_at_github_is_a_sentence_on_the_sign_in_page(self) -> None:
        self.github.outage = 503

        response = self.sign_in(_ADA)

        assert response.status_code == 502
        assert "GitHub did not complete the sign-in (HTTPStatusError). Try again" in response.content.decode()


class TestASignInPageWithNoApp(TestCase):
    def test_it_offers_no_forge_and_says_what_an_admin_does(self) -> None:
        page = self.client.get("/login/").content.decode()

        assert "/login/oauth/" not in page
        assert "connects GitHub under Settings" in page
