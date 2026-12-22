"""``github_app``: the ledger is listed anywhere, and repositories are confirmed only where the App's key is."""

import io

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.models import GitHubAppInstallation
from teatree.deploy_roles import ROLE_SETTING, Role


class TestTheAppCommand(TestCase):
    def setUp(self) -> None:
        installation = GitHubAppInstallation.objects.observed(
            app_id=900001, installation_id=900002, account_login="example-owner"
        )
        installation.add_pending([900003])

    def test_status_lists_each_installation_with_its_confirmed_and_pending_repositories(self) -> None:
        out = io.StringIO()

        call_command("github_app", "status", stdout=out)

        assert "App 900001 installation 900002 (example-owner): confirmed none, pending [900003]" in out.getvalue()

    def test_confirming_outside_the_forge_writer_is_refused_by_naming_where_the_key_is(self) -> None:
        err = io.StringIO()
        with pytest.MonkeyPatch.context() as env:
            env.setenv(ROLE_SETTING, Role.ADMIN)
            with pytest.raises(SystemExit) as stopped:
                call_command(
                    "github_app",
                    "confirm-repos",
                    "--app-id",
                    "900001",
                    "--installation-id",
                    "900002",
                    "--repo-id",
                    "900003",
                    stderr=err,
                )

        assert stopped.value.code == 1
        assert Role.FORGE_WRITER in err.getvalue()
        assert GitHubAppInstallation.objects.get().active_repo_ids == []
