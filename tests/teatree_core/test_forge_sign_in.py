from urllib.parse import quote

from django.contrib.auth import get_user_model
from django.test import TestCase

from teatree.core.models import ConfigSetting
from teatree.core.operator_auth.operator_login import create_local_login_link

_PASSWORD = "a-usable-password-for-tests"
_PAGES = ("/login/", "/admin/login/")
#: What each route of a provider the instance configured no app for answers: no sign-in starts, nobody gets in.
_UNCONFIGURED_PROVIDER_ANSWERS = {"start": 503, "approvals": 403, "callback": 403}
_APPS = {
    "gitlab": {
        "client_id": "gitlab-client",
        "client_secret_pass_key": "gitlab/oauth-app",
        "redirect_uri": "http://127.0.0.1:18000/login/oauth/gitlab/callback/",
    },
}


class TestSignInPage(TestCase):
    def setUp(self) -> None:
        ConfigSetting.objects.create(scope="", key="operator_oauth_apps", value=_APPS)

    def test_both_login_routes_answer_anonymously_with_a_gitlab_button_and_no_password_form(self) -> None:
        for path in _PAGES:
            with self.subTest(path=path):
                response = self.client.get(path)
                body = response.content.decode()

                assert response.status_code == 200
                assert "/login/oauth/gitlab/start/" in body
                assert "/login/oauth/github/" not in body
                assert 'type="password"' not in body

    def test_the_destination_is_carried_to_the_gitlab_start(self) -> None:
        response = self.client.get("/login/", {"next": "/dash/board/"})

        assert f"/login/oauth/gitlab/start/?next={quote('/dash/board/', safe='')}" in response.content.decode()

    def test_a_signed_in_operator_is_sent_on_to_the_destination(self) -> None:
        self.client.force_login(get_user_model().objects.create_superuser("amy", "amy@example.test", _PASSWORD))

        response = self.client.get("/login/", {"next": "/dash/"})

        assert response.status_code == 302
        assert response.headers["Location"] == "/dash/"

    def test_a_destination_on_another_host_is_not_followed(self) -> None:
        self.client.force_login(get_user_model().objects.create_superuser("amy", "amy@example.test", _PASSWORD))

        response = self.client.get("/login/", {"next": "https://elsewhere.example/steal"})

        assert response.headers["Location"] == "/dash/"

    def test_a_signed_in_operator_with_no_destination_lands_on_the_dashboard(self) -> None:
        self.client.force_login(get_user_model().objects.create_superuser("amy", "amy@example.test", _PASSWORD))

        response = self.client.get("/login/")

        assert response.status_code == 302
        assert response.headers["Location"] == "/dash/"

    def test_a_signed_in_user_who_is_not_staff_is_shown_the_sign_in_page_not_sent_on(self) -> None:
        self.client.force_login(get_user_model().objects.create_user("visitor", "visitor@example.test", _PASSWORD))

        response = self.client.get("/login/", {"next": "/dash/"})

        assert response.status_code == 200
        assert "/login/oauth/gitlab/start/" in response.content.decode()


class TestOnlyGitLabSignsIn(TestCase):
    def setUp(self) -> None:
        ConfigSetting.objects.create(scope="", key="operator_oauth_apps", value=_APPS)

    def test_gitlab_starts_a_sign_in_while_a_provider_with_no_app_signs_nobody_in(self) -> None:
        started = self.client.get("/login/oauth/gitlab/start/")

        assert started.status_code == 302
        assert "/oauth/authorize" in started.headers["Location"]
        for route, status in _UNCONFIGURED_PROVIDER_ANSWERS.items():
            with self.subTest(route=route):
                assert self.client.get(f"/login/oauth/github/{route}/").status_code == status
                assert "_auth_user_id" not in self.client.session


class TestTheLocalShellLinkStillSignsTheAdminIn(TestCase):
    def test_the_link_signs_in_a_user_with_no_gitlab_identity_and_the_next_request_keeps_them_in(self) -> None:
        admin = get_user_model().objects.create_superuser("admin", "admin@example.test", _PASSWORD)

        link = self.client.get(create_local_login_link(admin, "/admin/"))

        assert link.status_code == 302
        assert link.headers["Location"] == "/admin/"
        assert self.client.session["_auth_user_id"] == str(admin.pk)
        assert self.client.get("/admin/").status_code == 200


class TestPasswordSignInIsRefused(TestCase):
    def test_a_password_post_signs_nobody_in_not_even_a_user_with_a_usable_password(self) -> None:
        get_user_model().objects.create_superuser("admin", "admin@example.test", _PASSWORD)

        for path in _PAGES:
            with self.subTest(path=path):
                response = self.client.post(path, {"username": "admin", "password": _PASSWORD})

                assert response.status_code == 405
                assert "_auth_user_id" not in self.client.session
                assert self.client.get("/admin/").status_code == 302


class TestTheDashboardNeedsASignedInUser(TestCase):
    def test_an_anonymous_request_to_a_dashboard_page_goes_to_login(self) -> None:
        for path in ("/dash/board/", "/dash/"):
            with self.subTest(path=path):
                response = self.client.get(path)

                assert response.status_code == 302
                assert response.headers["Location"].startswith("/login/")
