"""A dashboard page is named the same from the dashboard and from the `t3` CLI, at the factory's own address."""

from pathlib import Path

from django.conf import settings
from django.test import TestCase, override_settings

import teatree
from teatree.core.models import ConfigSetting
from teatree.core.operator_auth import dashboard_link

_CLI_ROUTES = "teatree.urls"
_SIGN_IN_APP = {
    "gitlab": {
        "client_id": "gitlab-client",
        "client_secret_pass_key": "gitlab/oauth-app",
        "redirect_uri": "https://factory.example.test/login/oauth/gitlab/callback/",
    }
}


class TestTheDashboardLink(TestCase):
    def test_the_page_is_looked_up_in_the_routes_the_dashboard_serves(self) -> None:
        assert settings.ROOT_URLCONF == dashboard_link.DASHBOARD_ROUTES

    @override_settings(ROOT_URLCONF=_CLI_ROUTES, CSRF_TRUSTED_ORIGINS=["https://named.example.test"])
    def test_a_cli_process_that_serves_only_core_routes_still_names_the_page(self) -> None:
        assert dashboard_link.dashboard_link("user-secrets") == "https://named.example.test/dash/me/secrets/"

    @override_settings(ROOT_URLCONF=_CLI_ROUTES, CSRF_TRUSTED_ORIGINS=[])
    def test_with_no_trusted_origin_the_address_people_sign_in_at_is_used(self) -> None:
        ConfigSetting.objects.create(scope="", key="operator_oauth_apps", value=_SIGN_IN_APP)

        assert dashboard_link.dashboard_link("user-secrets") == "https://factory.example.test/dash/me/secrets/"

    @override_settings(CSRF_TRUSTED_ORIGINS=[])
    def test_an_instance_people_sign_in_to_with_github_alone_is_named_by_that_address(self) -> None:
        app = {**_SIGN_IN_APP["gitlab"], "redirect_uri": "https://factory.example.test/login/oauth/github/callback/"}
        ConfigSetting.objects.create(scope="", key="operator_oauth_apps", value={"github": app})

        assert dashboard_link.dashboard_link("user-secrets") == "https://factory.example.test/dash/me/secrets/"

    @override_settings(CSRF_TRUSTED_ORIGINS=[])
    def test_a_factory_that_names_no_address_gives_the_bare_path(self) -> None:
        assert dashboard_link.dashboard_link("user-secrets") == "/dash/me/secrets/"


def test_one_home_names_the_factory_address_a_dashboard_link_starts_with() -> None:
    src = Path(teatree.__file__).parent
    readers = sorted(
        str(path.relative_to(src))
        for path in src.rglob("*.py")
        if "settings.CSRF_TRUSTED_ORIGINS" in path.read_text(encoding="utf-8")
    )
    assert readers == ["core/operator_auth/dashboard_link.py"]
