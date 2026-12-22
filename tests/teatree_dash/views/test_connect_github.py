"""An admin connects GitHub from the dashboard: one form to GitHub, one confirmation there, and the button is offered."""
# test-path: cross-cutting — the dashboard view and the sign-in it records.

import html
import json
import re
from dataclasses import dataclass
from unittest.mock import patch
from urllib.parse import urlsplit

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings

from teatree.core.models import ConfigSetting, OperatorIdentity
from teatree.core.operator_auth import github_app_setup
from teatree.core.operator_auth.dashboard_roles import DashRole
from teatree.core.operator_auth.operator_login import create_local_login_link
from teatree.utils.secrets import SecretStoreError, read_pass
from tests._github_sign_in_fake import Account, SignInGitHub
from tests.teatree_dash.signed_in import signed_in

_HOST = "factory.example"
_ORIGIN = f"https://{_HOST}"
_PAGE = "/dash/settings/github/"
_FORM = re.compile(r'<form method="post" action="([^"]+)">\s*<input type="hidden" name="manifest" value="([^"]+)">')
_ADA = Account("Ada-Codes", 41)
_GITLAB_APP = {
    "client_id": "gitlab-client",
    "client_secret_pass_key": "gitlab/oauth-app",
    "redirect_uri": f"{_ORIGIN}/login/oauth/gitlab/callback/",
}
_BEHIND_A_PROXY = override_settings(
    ALLOWED_HOSTS=[_HOST], SECURE_PROXY_SSL_HEADER=("HTTP_X_FORWARDED_PROTO", "https"), SESSION_COOKIE_SECURE=True
)


@dataclass
class Browser:
    """A browser at the instance's https address; the proxy in front passes plain http on, with its two headers."""

    client: Client
    host: str = _HOST
    forwarded_proto: str = "https"

    def get(self, address: str) -> object:
        parts = urlsplit(address)
        path = f"{parts.path}?{parts.query}" if parts.query else parts.path
        headers = {"host": self.host, "x-forwarded-proto": self.forwarded_proto}
        return self.client.get(path, headers=headers)

    def page(self) -> str:
        return self.get(_PAGE).content.decode()

    def form(self) -> tuple[str, str]:
        found = _FORM.search(self.page())
        assert found is not None, "the page has no form that goes to GitHub"
        action, manifest = found.groups()
        return html.unescape(action), html.unescape(manifest)


def _apps() -> dict[str, dict[str, str]]:
    return ConfigSetting.objects.get_effective("operator_oauth_apps") or {}


class ConnectGitHubCase(TestCase):
    def setUp(self) -> None:
        self.enterContext(_BEHIND_A_PROXY)
        self.github = self.enterContext(SignInGitHub().serving())
        self.ada = Browser(signed_in("ada", DashRole.ADMIN))
        self.user = get_user_model().objects.get(username="ada")

    def connect(self, account: Account = _ADA) -> str:
        """Press the button, confirm on GitHub, come back; returns the page the admin ends on."""
        returned = self.ada.get(self.github.confirm_app(*self.ada.form(), account))
        assert (returned.status_code, returned.headers["Location"]) == (302, _PAGE)
        return self.ada.page()


class TestConnecting(ConnectGitHubCase):
    def test_from_the_one_use_link_to_a_sign_in_with_github_and_nothing_is_copied(self) -> None:
        self.ada = Browser(Client())
        landed = self.ada.get(create_local_login_link(self.user, _PAGE))
        assert landed.headers["Location"] == _PAGE

        page = self.connect()

        assert "the GitHub account Ada-Codes signs in here as you" in page
        assert _apps() == {
            "github": {
                "client_id": "Iv-0",
                "client_secret_pass_key": "github/oauth-app",
                "redirect_uri": f"{_ORIGIN}/login/oauth/github/callback/",
            }
        }
        assert read_pass("github/oauth-app") == "app-secret-0"
        visitor = Browser(Client())
        assert "Sign in with GitHub" in visitor.get("/login/").content.decode()
        start = visitor.get("/login/oauth/github/start/")
        assert visitor.get(self.github.authorize(start.headers["Location"], _ADA)).status_code == 302
        assert visitor.client.session["_auth_user_id"] == str(self.user.pk)

    def test_the_app_asks_for_nothing_is_private_and_comes_back_to_this_instance_only(self) -> None:
        manifest = json.loads(self.ada.form()[1])

        assert (manifest["default_permissions"], manifest["default_events"], manifest["public"]) == ({}, [], False)
        assert manifest["hook_attributes"] == {"url": "https://webhook.invalid/", "active": False}
        assert manifest["request_oauth_on_install"] is False
        assert manifest["url"] == _ORIGIN
        assert manifest["redirect_url"] == f"{_ORIGIN}{_PAGE}done/"
        assert manifest["callback_urls"] == [f"{_ORIGIN}/login/oauth/github/callback/"]

    def test_the_app_s_private_key_and_webhook_secret_are_kept_nowhere(self) -> None:
        page = self.connect()

        kept = f"{page}{_apps()}{dict(self.ada.client.session)}{read_pass('github/oauth-app')}"
        assert "app-private-key" not in kept
        assert "app-webhook-secret" not in kept

    def test_the_other_forge_s_app_stays_and_a_second_app_replaces_the_first(self) -> None:
        ConfigSetting.objects.create(scope="", key="operator_oauth_apps", value={"gitlab": _GITLAB_APP})

        self.connect()
        assert "Delete the old one on GitHub" in self.ada.page()
        self.connect()

        assert _apps()["gitlab"] == _GITLAB_APP
        assert (_apps()["github"]["client_id"], read_pass("github/oauth-app")) == ("Iv-1", "app-secret-1")

    def test_settings_leads_to_the_page(self) -> None:
        assert f'href="{_PAGE}"' in self.ada.get("/dash/settings/").content.decode()


class TestWhoseAccountTheAdminSignsInWith(ConnectGitHubCase):
    def test_a_login_only_written_down_gives_way_to_the_account_that_confirmed(self) -> None:
        OperatorIdentity.objects.create(user=self.user, platform="github", handle="ada")

        self.connect()

        held = OperatorIdentity.objects.filter(platform="github").values_list("user", "handle", "external_id")
        assert list(held) == [(self.user.pk, "ada-codes", "41")]

    def test_an_organisation_s_app_and_an_account_already_somebody_s_change_no_identity(self) -> None:
        other = get_user_model().objects.create(username="bo")
        OperatorIdentity.objects.create(user=other, platform="github", handle="ada-codes", external_id="41")
        before = list(OperatorIdentity.objects.order_by("pk").values())

        for account in (Account("acme", 7, type="Organization"), _ADA):
            with self.subTest(account=account.login):
                assert "People an admin invited can sign in with it" in self.connect(account)
                assert list(OperatorIdentity.objects.order_by("pk").values()) == before


class TestTheAddress(ConnectGitHubCase):
    def test_plain_http_is_refused_before_github_makes_an_app_and_names_the_proxy_setting(self) -> None:
        self.ada.client.defaults["wsgi.url_scheme"] = "http"
        self.ada.forwarded_proto = "http"
        with override_settings(SESSION_COOKIE_SECURE=False):
            page = self.ada.page()

        assert "This page was opened at http://factory.example" in page
        assert "FACTORY_TRUST_FORWARDED_PROTO=1" in page
        assert _FORM.search(page) is None

    def test_a_host_the_instance_does_not_allow_gets_no_page(self) -> None:
        self.ada.host = "elsewhere.example"

        assert self.ada.get(_PAGE).status_code == 400

    @override_settings(ALLOWED_HOSTS=["localhost"], SECURE_PROXY_SSL_HEADER=None, SESSION_COOKIE_SECURE=False)
    def test_localhost_works_without_https(self) -> None:
        self.ada.host = "localhost:8000"
        self.ada.client.cookies.clear()
        self.ada.get(create_local_login_link(self.user, _PAGE))

        self.connect()

        assert _apps()["github"]["redirect_uri"] == "http://localhost:8000/login/oauth/github/callback/"


class TestAnAnswerThatDoesNotFit(ConnectGitHubCase):
    def assert_nothing_connected(self) -> None:
        assert _apps() == {}
        assert read_pass("github/oauth-app") == ""

    def test_an_answer_this_page_did_not_ask_for_is_refused_before_github_is_asked(self) -> None:
        back = self.github.confirm_app(*self.ada.form(), _ADA)
        another_admin = Browser(signed_in("cy", DashRole.ADMIN))
        for browser, address in (
            (another_admin, back),
            (self.ada, f"{_PAGE}done/?code=new-app-0&state=guessed"),
            (self.ada, back),
        ):
            with self.subTest(address=address):
                browser.get(address)

                assert "was not asked for here" in browser.page()
        assert self.github.requests == []
        self.assert_nothing_connected()

    def test_a_page_opened_twice_still_takes_the_answer_to_the_first(self) -> None:
        first = self.ada.form()
        self.ada.form()

        self.ada.get(self.github.confirm_app(*first, _ADA))

        assert "GitHub is connected" in self.ada.page()

    def test_an_answer_works_once(self) -> None:
        back = self.github.confirm_app(*self.ada.form(), _ADA)
        self.ada.get(back)
        self.ada.page()

        self.ada.get(back)

        assert "was not asked for here" in self.ada.page()

    def test_an_outage_at_github_says_where_to_delete_the_app(self) -> None:
        self.github.outage = 503

        page = self.connect()

        assert "GitHub did not hand the app over (HTTPStatusError)" in page
        assert github_app_setup.APPS_PAGE in page
        self.assert_nothing_connected()


class TestTheSecretStore(ConnectGitHubCase):
    def test_an_instance_that_cannot_store_the_secret_says_so_before_github_makes_an_app(self) -> None:
        with patch.object(github_app_setup, "secret_writable", return_value=False):
            page = self.ada.page()

        assert "its secret writer is not running" in page
        assert _FORM.search(page) is None

    def test_a_refused_write_offers_no_button_and_never_shows_the_secret(self) -> None:
        with patch.object(github_app_setup, "write_pass", side_effect=SecretStoreError("the cluster refused")):
            page = self.connect()

        assert "could not be stored here: the cluster refused" in page
        assert "app-secret" not in page
        assert _apps() == {}


class TestWhoMayConnect(ConnectGitHubCase):
    def test_a_collaborator_opens_neither_the_page_nor_its_return_address(self) -> None:
        collaborator = Browser(signed_in("co", DashRole.COLLABORATOR))

        assert [collaborator.get(path).status_code for path in (_PAGE, f"{_PAGE}done/")] == [403, 403]
        assert Browser(Client()).get(_PAGE).headers["Location"].startswith("/login/")
