from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import httpx
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from typer.testing import CliRunner

from teatree.cli import app
from teatree.core.models import OperatorGrant
from teatree.utils.loopback_forward import ForwardResult

runner = CliRunner()


class OperatorLoginCliTestCase(TestCase):
    @patch("teatree.cli.login.webbrowser.open")
    @patch("teatree.cli.login.httpx.get")
    @patch("teatree.cli.login.client_for_url")
    @patch("teatree.utils.host_os.running_in_a_container", return_value=False)
    def test_native_login_opens_the_configured_oauth_start(
        self, container: Mock, transport: Mock, get: Mock, browser: Mock
    ) -> None:
        get.return_value = httpx.Response(
            302, request=httpx.Request("GET", "http://127.0.0.1:8000/login/oauth/gitlab/start/")
        )
        transport.return_value.get.side_effect = get
        result = runner.invoke(app, ["login", "gitlab"])
        assert result.exit_code == 0
        browser.assert_called_once_with("http://127.0.0.1:8000/login/oauth/gitlab/start/")
        container.assert_called_once()

    @patch("teatree.cli.login.webbrowser.open")
    @patch("teatree.cli.login.client_for_url")
    @patch("teatree.utils.host_os.running_in_a_container", return_value=False)
    def test_native_approval_opens_browser_without_probing_session_protected_route(
        self, container: Mock, transport: Mock, browser: Mock
    ) -> None:
        transport.return_value.get.return_value = httpx.Response(
            200, request=httpx.Request("GET", "http://127.0.0.1:8000/admin/login/")
        )
        result = runner.invoke(app, ["login", "gitlab", "--approvals"])

        assert result.exit_code == 0
        transport.return_value.get.assert_called_once_with("http://127.0.0.1:8000/admin/login/", headers={}, timeout=5)
        browser.assert_called_once_with("http://127.0.0.1:8000/login/oauth/gitlab/approvals/")

    @patch("teatree.cli.login.webbrowser.open")
    @patch("teatree.cli.login.client_for_url")
    @patch("teatree.utils.host_os.running_in_a_container", return_value=False)
    def test_native_approval_refuses_unreachable_admin(self, container: Mock, transport: Mock, browser: Mock) -> None:
        transport.return_value.get.return_value = httpx.Response(
            503, request=httpx.Request("GET", "http://127.0.0.1:8000/admin/login/")
        )

        result = runner.invoke(app, ["login", "gitlab", "--approvals"])

        assert result.exit_code == 1
        assert "Admin did not start OAuth" in result.output
        browser.assert_not_called()

    @patch("teatree.cli.login.webbrowser.open")
    @patch("teatree.cli.login.client_for_url")
    def test_login_refuses_a_forge_with_no_sign_in(self, transport: Mock, browser: Mock) -> None:
        result = runner.invoke(app, ["login", "bitbucket"])

        assert result.exit_code == 2
        assert "Choose one of: github, gitlab." in result.output
        transport.assert_not_called()
        browser.assert_not_called()

    @patch("teatree.cli.admin.data_dir_root")
    @patch("teatree.cli.login.ensure_admin_forward")
    @patch("teatree.utils.host_os.running_in_a_container", return_value=True)
    def test_container_login_records_the_forward_url_for_host_browser(
        self, container: Mock, forward: Mock, data_dir: Mock
    ) -> None:
        with TemporaryDirectory() as directory:
            data_dir.return_value = Path(directory)
            forward.return_value = ForwardResult(url="http://127.0.0.1:8803")
            result = runner.invoke(app, ["login", "gitlab"])
            assert result.exit_code == 0
            assert (Path(directory) / "admin-browse-url").read_text().strip() == (
                "http://127.0.0.1:8803/login/oauth/gitlab/start/"
            )
            container.assert_called_once()

    @patch("teatree.core.operator_auth.operator_oauth.revoke_operator_grant")
    def test_logout_selects_one_operators_grant_and_requires_username_when_ambiguous(self, revoke: Mock) -> None:
        alice = get_user_model().objects.create_superuser("alice", email="", password="unused")
        bob = get_user_model().objects.create_superuser("bob", email="", password="unused")
        OperatorGrant.objects.create(user=alice, forge="gitlab", expires_at=timezone.now())
        OperatorGrant.objects.create(user=bob, forge="gitlab", expires_at=timezone.now())

        ambiguous = runner.invoke(app, ["logout", "gitlab"])
        assert ambiguous.exit_code == 1
        revoke.assert_not_called()

        selected = runner.invoke(app, ["logout", "gitlab", "--user", "bob"])
        assert selected.exit_code == 0
        revoke.assert_called_once_with(bob, "gitlab")

    @patch(
        "teatree.core.operator_auth.operator_oauth.revoke_operator_grant",
        side_effect=RuntimeError("operator gitlab grant is still active or could not be verified"),
    )
    def test_a_failed_revoke_exits_one_and_keeps_the_grant(self, revoke: Mock) -> None:
        alice = get_user_model().objects.create_superuser("alice", email="", password="unused")
        OperatorGrant.objects.create(user=alice, forge="gitlab", expires_at=timezone.now())

        result = runner.invoke(app, ["logout", "gitlab"])

        assert result.exit_code == 1
        assert "still active" in result.output
        assert OperatorGrant.objects.filter(user=alice, forge="gitlab").exists()
        revoke.assert_called_once_with(alice, "gitlab")
