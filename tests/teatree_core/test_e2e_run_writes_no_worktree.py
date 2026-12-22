"""A run of the specs only looks the checkout up: it registers no worktree and falls back to the specs repo."""

import shutil
import subprocess
from contextlib import nullcontext
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import override_settings

from teatree.config.e2e_repo import E2ERepo
from teatree.core.management.commands import _e2e_external
from teatree.core.management.commands import _e2e_runners as e2e_runners
from teatree.core.management.commands._e2e_run_result import BrowserRunResult
from teatree.core.models import Worktree

pytestmark = pytest.mark.usefixtures("e2e_scene")

SPEC = "e2e/specs/smoke.spec.ts"
#: The scene client's suite, as the instance's ``e2e_repos`` declares it.
SUITE = E2ERepo(name="example-client", url="https://gitlab.com/example-group/example-client.git", branch="master")


class TestE2eRunWritesNoWorktree:
    @pytest.mark.django_db
    def test_a_deployed_target_run_from_an_unregistered_checkout_writes_no_worktree_row(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        checkout, specs = tmp_path / "checkout", tmp_path / "specs"
        checkout.mkdir()
        specs.mkdir()
        subprocess.run([shutil.which("git") or "git", "init", "-q", "-b", "main", str(checkout)], check=True)
        monkeypatch.chdir(checkout)
        monkeypatch.setenv("PWD", str(checkout))
        monkeypatch.delenv("T3_ORIG_CWD", raising=False)
        monkeypatch.setenv("BASE_URL", "https://tenanta-qa.web.example.com")
        monkeypatch.setenv("E2E_TENANT", "tenanta")
        monkeypatch.setenv("T3_OVERLAY_NAME", "t3-teatree")
        monkeypatch.setattr("teatree.seam_default.e2e_repo.load_e2e_repos", lambda: [SUITE])
        rows_before = Worktree.objects.count()

        with (
            patch.object(e2e_runners, "resolve_external_specs_path", return_value=nullcontext(specs)) as clone,
            patch.object(_e2e_external, "run_playwright_suite", return_value=BrowserRunResult(0, "green", "1 passed")),
            override_settings(FACTORY_OVERLAY="t3-teatree"),
        ):
            call_command("run", "e2e", SPEC, target="qa")

        assert Worktree.objects.count() == rows_before
        clone.assert_called_once()
        assert clone.call_args.kwargs["overlay_repo"] == SUITE
