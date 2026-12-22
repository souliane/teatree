"""The default overlay fixes the repositories it maintains itself and reports on every other one."""

from django.test import TestCase
from typer.testing import CliRunner

from teatree.approvals.self_maintained import SELF_MAINTAINED_REPOS
from teatree.cli import app
from teatree.core.models import ConfigSetting
from teatree.core.overlays.review import RepoFixMode
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.seam_default.overlay import DefaultOverlay

_FACTORY = "example-group/tooling/example-factory"
_BILLINGAPI = "example-group/tooling/billingapi"
_PRODUCT = "example-group/example-product"


def _maintain(*repos: str) -> None:
    ConfigSetting.objects.set_value("overlays", {FACTORY_OVERLAY: {SELF_MAINTAINED_REPOS: list(repos)}})


class TestRepoFixMode(TestCase):
    def test_the_self_maintained_repos_are_fixed_and_every_other_repo_is_reported(self) -> None:
        _maintain(_FACTORY, _BILLINGAPI)
        overlay = DefaultOverlay()

        assert overlay.repo_fix_mode(_FACTORY) is RepoFixMode.FIX
        assert overlay.repo_fix_mode(_BILLINGAPI) is RepoFixMode.FIX
        assert overlay.repo_fix_mode(_PRODUCT) is RepoFixMode.REPORT

    def test_a_box_with_no_self_maintained_list_reports_on_every_repo(self) -> None:
        assert DefaultOverlay().repo_fix_mode(_FACTORY) is RepoFixMode.REPORT

    def test_the_repo_mode_command_prints_the_overlay_answer(self) -> None:
        _maintain(_FACTORY, _BILLINGAPI)
        runner = CliRunner()

        assert runner.invoke(app, ["tool", "repo-mode", _BILLINGAPI]).stdout.strip() == "fix"
        assert runner.invoke(app, ["tool", "repo-mode", _PRODUCT]).stdout.strip() == "report"
