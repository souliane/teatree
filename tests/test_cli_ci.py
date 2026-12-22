"""Tests for CI-related CLI commands extracted from test_cli.py."""

import json
import shutil
import subprocess
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from coverage import CoverageData
from typer.testing import CliRunner

import teatree.backends.gitlab.api as gitlab_api_mod
import teatree.core.backend_factory as backend_factory_mod
import teatree.core.overlay_loader as overlay_loader_mod
import teatree.utils.git as git_mod
import teatree.utils.run as utils_run_mod
from teatree.backends.gitlab.ci import GitLabCIService
from teatree.cli import app
from teatree.cli.ci import CICommands
from teatree.core.backend_protocols import PipelineRead
from teatree.core.overlay import OverlayBase, OverlayConfig

runner = CliRunner()
_GIT = shutil.which("git") or "git"


class _RepoOwningConfig(OverlayConfig):
    def get_gitlab_token(self) -> str:
        return "gl-test-token"


class _RepoOwningOverlay(OverlayBase):
    """Owns ``group/repo`` and carries a GitLab token."""

    config = _RepoOwningConfig()

    def get_repos(self):
        return []

    def get_provision_steps(self, worktree):
        return []

    def get_workspace_repos(self) -> list[str]:
        return ["group/repo"]


class _UnrelatedOverlay(OverlayBase):
    """A second registered overlay so active resolution is ambiguous."""

    def get_repos(self):
        return []

    def get_provision_steps(self, worktree):
        return []

    def get_workspace_repos(self) -> list[str]:
        return ["other/thing"]


# ── CICommands.get_ci_service() ──────────────────────────────────────


class TestGetCIService:
    def test_from_env(self, monkeypatch):
        """Creates service from env when overlay + repo resolution find nothing."""
        monkeypatch.setenv("GITLAB_TOKEN", "token")
        with (
            patch.object(backend_factory_mod, "ci_service_from_overlay", side_effect=Exception("no django")),
            patch.object(overlay_loader_mod, "get_overlay_for_repo", return_value=None),
        ):
            service = CICommands.get_ci_service()
            assert service is not None

    def test_no_token(self, monkeypatch):
        monkeypatch.delenv("GITLAB_TOKEN", raising=False)
        with (
            patch.object(backend_factory_mod, "ci_service_from_overlay", side_effect=Exception("no django")),
            patch.object(overlay_loader_mod, "get_overlay_for_repo", return_value=None),
        ):
            assert CICommands.get_ci_service() is None

    def test_resolves_service_from_repo_owning_overlay(self, tmp_path, monkeypatch):
        """Resolve the CI service via the repo's owning overlay when no overlay is active."""
        subprocess.run([_GIT, "-C", str(tmp_path), "init", "-q", "-b", "main"], check=True, capture_output=True)
        subprocess.run(
            [_GIT, "-C", str(tmp_path), "remote", "add", "origin", "git@gitlab.com:group/repo.git"],
            check=True,
            capture_output=True,
        )
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("T3_OVERLAY_NAME", raising=False)
        monkeypatch.delenv("GITLAB_TOKEN", raising=False)
        overlays = {"a": _RepoOwningOverlay(), "b": _UnrelatedOverlay()}
        with patch.object(overlay_loader_mod, "_discover_overlays", return_value=overlays):
            service = CICommands.get_ci_service()
        assert isinstance(service, GitLabCIService)


# ── CICommands.get_ci_project() ──────────────────────────────────────


class TestGetCIProject:
    def test_from_overlay(self):
        """Returns overlay path when available."""
        mock_overlay = MagicMock()
        mock_overlay.get_ci_project_path.return_value = "org/repo"
        with (
            patch("django.setup"),
            patch.object(overlay_loader_mod, "get_overlay", return_value=mock_overlay),
        ):
            result = CICommands.get_ci_project()
            assert result == "org/repo"

    def test_fallback_to_remote(self):
        """Falls back to git remote."""
        mock_project_info = MagicMock(path_with_namespace="org/repo-from-remote")
        with (
            patch("django.setup", side_effect=Exception("no django")),
            patch.object(gitlab_api_mod, "GitLabAPI") as mock_api_cls,
        ):
            mock_api_cls.return_value.resolve_project_from_remote.return_value = mock_project_info
            result = CICommands.get_ci_project()
            assert result == "org/repo-from-remote"

    def test_no_remote(self):
        """Returns empty string when no remote."""
        with (
            patch("django.setup", side_effect=Exception("no django")),
            patch.object(gitlab_api_mod, "GitLabAPI") as mock_api_cls,
        ):
            mock_api_cls.return_value.resolve_project_from_remote.return_value = None
            result = CICommands.get_ci_project()
            assert result == ""

    def test_overlay_returns_empty(self):
        """Falls back to remote when overlay returns empty path."""
        mock_overlay = MagicMock()
        mock_overlay.get_ci_project_path.return_value = ""
        mock_project_info = MagicMock(path_with_namespace="org/fallback")
        with (
            patch("django.setup"),
            patch.object(overlay_loader_mod, "get_overlay", return_value=mock_overlay),
            patch.object(gitlab_api_mod, "GitLabAPI") as mock_api_cls,
        ):
            mock_api_cls.return_value.resolve_project_from_remote.return_value = mock_project_info
            result = CICommands.get_ci_project()
            assert result == "org/fallback"


# ── CICommands.current_git_branch() ──────────────────────────────────


class TestCurrentGitBranch:
    def test_success(self):
        with patch.object(utils_run_mod.subprocess, "run") as mock_run:
            mock_run.return_value = MagicMock(stdout="feature-branch\n", returncode=0)
            assert CICommands.current_git_branch() == "feature-branch"

    def test_failure(self):
        with patch.object(utils_run_mod.subprocess, "run") as mock_run:
            mock_run.return_value = MagicMock(stdout="", returncode=128)
            assert CICommands.current_git_branch() == ""


# ── _require_ci helper ────────────────────────────────────────────────


class TestRequireCI:
    def test_cancel_no_service(self, monkeypatch):
        """Cancel fails without CI service."""
        monkeypatch.delenv("GITLAB_TOKEN", raising=False)
        monkeypatch.delenv("GITLAB_TOKEN", raising=False)
        with patch.object(CICommands, "get_ci_service", return_value=None):
            result = runner.invoke(app, ["ci", "cancel"])
            assert result.exit_code == 1
            assert "No CI service" in result.output

    def test_fetch_errors_no_service(self):
        with patch.object(CICommands, "get_ci_service", return_value=None):
            result = runner.invoke(app, ["ci", "fetch-errors"])
            assert result.exit_code == 1

    def test_fetch_failed_tests_no_service(self):
        with patch.object(CICommands, "get_ci_service", return_value=None):
            result = runner.invoke(app, ["ci", "fetch-failed-tests"])
            assert result.exit_code == 1

    def test_trigger_e2e_no_service(self):
        with patch.object(CICommands, "get_ci_service", return_value=None):
            result = runner.invoke(app, ["ci", "trigger-e2e"])
            assert result.exit_code == 1

    def test_quality_check_no_service(self):
        with patch.object(CICommands, "get_ci_service", return_value=None):
            result = runner.invoke(app, ["ci", "quality-check"])
            assert result.exit_code == 1


# ── CLI command wrappers ──────────────────────────────────────────────


class TestCICommands:
    def test_cancel_no_branch(self, monkeypatch):
        """Cancel fails when branch cannot be detected."""
        mock_ci = MagicMock()
        with (
            patch.object(CICommands, "get_ci_service", return_value=mock_ci),
            patch.object(CICommands, "get_ci_project", return_value="org/repo"),
            patch.object(CICommands, "current_git_branch", return_value=""),
        ):
            result = runner.invoke(app, ["ci", "cancel"])
            assert result.exit_code == 1
            assert "Could not detect branch" in result.output

    def test_cancel_with_results(self):
        """Cancel shows cancelled pipelines."""
        mock_ci = MagicMock()
        mock_ci.cancel_pipelines.return_value = [123, 456]
        with (
            patch.object(CICommands, "get_ci_service", return_value=mock_ci),
            patch.object(CICommands, "get_ci_project", return_value="org/repo"),
            patch.object(CICommands, "current_git_branch", return_value="main"),
        ):
            result = runner.invoke(app, ["ci", "cancel"])
            assert result.exit_code == 0
            assert "Cancelled 2" in result.output

    def test_cancel_no_pipelines(self):
        """Cancel shows message when no pipelines found."""
        mock_ci = MagicMock()
        mock_ci.cancel_pipelines.return_value = []
        with (
            patch.object(CICommands, "get_ci_service", return_value=mock_ci),
            patch.object(CICommands, "get_ci_project", return_value="org/repo"),
            patch.object(CICommands, "current_git_branch", return_value="main"),
        ):
            result = runner.invoke(app, ["ci", "cancel"])
            assert result.exit_code == 0
            assert "No running/pending" in result.output

    def test_cancel_with_explicit_branch(self):
        """Cancel uses explicit branch argument."""
        mock_ci = MagicMock()
        mock_ci.cancel_pipelines.return_value = [1]
        with (
            patch.object(CICommands, "get_ci_service", return_value=mock_ci),
            patch.object(CICommands, "get_ci_project", return_value="org/repo"),
        ):
            result = runner.invoke(app, ["ci", "cancel", "my-branch"])
            assert result.exit_code == 0
            mock_ci.cancel_pipelines.assert_called_once_with(project="org/repo", ref="my-branch")

    def test_divergence(self, monkeypatch, tmp_path):
        """Divergence shows ahead/behind counts."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").write_text("[project]\n")
        with (
            patch.object(git_mod, "run", side_effect=["", "3", "1"]),
            patch.object(git_mod, "current_branch", return_value="feature-branch"),
        ):
            result = runner.invoke(app, ["ci", "divergence"])
            assert result.exit_code == 0
            assert "3 ahead" in result.output
            assert "1 behind" in result.output

    def test_divergence_no_upstream(self, monkeypatch, tmp_path):
        """Divergence fails when no upstream configured."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").write_text("[project]\n")
        with patch.object(git_mod, "run", side_effect=Exception("no upstream")):
            result = runner.invoke(app, ["ci", "divergence"])
            assert result.exit_code == 1
            assert "No upstream" in result.output

    def test_fetch_errors_with_errors(self):
        """Fetch-errors shows error logs."""
        mock_ci = MagicMock()
        mock_ci.fetch_pipeline_errors.return_value = PipelineRead(findings=("Error in job build", "Error in job test"))
        with (
            patch.object(CICommands, "get_ci_service", return_value=mock_ci),
            patch.object(CICommands, "get_ci_project", return_value="org/repo"),
            patch.object(CICommands, "current_git_branch", return_value="main"),
        ):
            result = runner.invoke(app, ["ci", "fetch-errors"])
            assert result.exit_code == 0
            assert "Error in job build" in result.output

    def test_fetch_errors_no_errors(self):
        """Fetch-errors shows clean message."""
        mock_ci = MagicMock()
        mock_ci.fetch_pipeline_errors.return_value = PipelineRead()
        with (
            patch.object(CICommands, "get_ci_service", return_value=mock_ci),
            patch.object(CICommands, "get_ci_project", return_value="org/repo"),
            patch.object(CICommands, "current_git_branch", return_value="main"),
        ):
            result = runner.invoke(app, ["ci", "fetch-errors"])
            assert result.exit_code == 0
            assert "No errors found" in result.output

    def test_fetch_failed_tests_with_failures(self):
        """Fetch-failed-tests shows failed test IDs."""
        mock_ci = MagicMock()
        mock_ci.fetch_failed_tests.return_value = PipelineRead(findings=("test_foo", "test_bar"))
        with (
            patch.object(CICommands, "get_ci_service", return_value=mock_ci),
            patch.object(CICommands, "get_ci_project", return_value="org/repo"),
            patch.object(CICommands, "current_git_branch", return_value="main"),
        ):
            result = runner.invoke(app, ["ci", "fetch-failed-tests"])
            assert result.exit_code == 0
            assert "Failed tests (2)" in result.output
            assert "test_foo" in result.output

    def test_fetch_failed_tests_none(self):
        mock_ci = MagicMock()
        mock_ci.fetch_failed_tests.return_value = PipelineRead()
        with (
            patch.object(CICommands, "get_ci_service", return_value=mock_ci),
            patch.object(CICommands, "get_ci_project", return_value="org/repo"),
            patch.object(CICommands, "current_git_branch", return_value="main"),
        ):
            result = runner.invoke(app, ["ci", "fetch-failed-tests"])
            assert result.exit_code == 0
            assert "No failed tests" in result.output

    def test_trigger_e2e_success(self):
        """Trigger-e2e triggers pipeline."""
        mock_ci = MagicMock()
        mock_ci.trigger_pipeline.return_value = {"web_url": "https://ci/pipeline/1"}
        with (
            patch.object(CICommands, "get_ci_service", return_value=mock_ci),
            patch.object(CICommands, "get_ci_project", return_value="org/repo"),
            patch.object(CICommands, "current_git_branch", return_value="main"),
        ):
            result = runner.invoke(app, ["ci", "trigger-e2e"])
            assert result.exit_code == 0
            assert "Pipeline triggered" in result.output

    def test_trigger_e2e_error(self):
        mock_ci = MagicMock()
        mock_ci.trigger_pipeline.return_value = {"error": "forbidden"}
        with (
            patch.object(CICommands, "get_ci_service", return_value=mock_ci),
            patch.object(CICommands, "get_ci_project", return_value="org/repo"),
            patch.object(CICommands, "current_git_branch", return_value="main"),
        ):
            result = runner.invoke(app, ["ci", "trigger-e2e"])
            assert result.exit_code == 1
            assert "forbidden" in result.output

    def test_quality_check_success(self):
        mock_ci = MagicMock()
        mock_ci.quality_check.return_value = {
            "pipeline_id": 42,
            "status": "success",
            "total_count": 100,
            "success_count": 98,
            "failed_count": 2,
        }
        with (
            patch.object(CICommands, "get_ci_service", return_value=mock_ci),
            patch.object(CICommands, "get_ci_project", return_value="org/repo"),
            patch.object(CICommands, "current_git_branch", return_value="main"),
        ):
            result = runner.invoke(app, ["ci", "quality-check"])
            assert result.exit_code == 0
            assert "Pipeline 42" in result.output
            assert "Failed: 2" in result.output

    def test_quality_check_error(self):
        mock_ci = MagicMock()
        mock_ci.quality_check.return_value = {"error": "no pipeline"}
        with (
            patch.object(CICommands, "get_ci_service", return_value=mock_ci),
            patch.object(CICommands, "get_ci_project", return_value="org/repo"),
            patch.object(CICommands, "current_git_branch", return_value="main"),
        ):
            result = runner.invoke(app, ["ci", "quality-check"])
            assert result.exit_code == 1


class TestFetchUnreadablePipeline:
    """A pipeline the read never reached is UNKNOWN and exits 1 — never "none found"."""

    def _invoke(self, command: str, client: MagicMock):
        with (
            patch.object(CICommands, "get_ci_service", return_value=GitLabCIService(client=client)),
            patch.object(CICommands, "get_ci_project", return_value="org/repo"),
            patch.object(CICommands, "current_git_branch", return_value="main"),
        ):
            return runner.invoke(app, ["ci", command])

    def _client(self, *, resolves: bool = True, pipelines: list[dict] | None = None) -> MagicMock:
        client = MagicMock(spec=gitlab_api_mod.GitLabAPI)
        client.resolve_project.return_value = (
            gitlab_api_mod.ProjectInfo(project_id=42, path_with_namespace="org/repo", short_name="repo")
            if resolves
            else None
        )
        client.get_json.return_value = [] if pipelines is None else pipelines
        return client

    @pytest.mark.parametrize("command", ["fetch-failed-tests", "fetch-errors"])
    def test_an_unresolvable_project_is_unknown(self, command: str) -> None:
        result = self._invoke(command, self._client(resolves=False))

        assert result.exit_code == 1
        assert "could not resolve project: org/repo" in result.stderr
        assert "No failed tests" not in result.output
        assert "No errors found" not in result.output

    @pytest.mark.parametrize("command", ["fetch-failed-tests", "fetch-errors"])
    def test_a_ref_with_no_pipeline_is_unknown(self, command: str) -> None:
        result = self._invoke(command, self._client(pipelines=[]))

        assert result.exit_code == 1
        assert "no pipeline found for ref: main" in result.stderr

    def test_a_pipeline_with_no_test_report_is_unknown(self) -> None:
        client = self._client()
        client.get_json.side_effect = [[{"id": 500, "ref": "main"}], {"total_count": 0, "test_suites": []}]

        result = self._invoke("fetch-failed-tests", client)

        assert result.exit_code == 1
        assert "pipeline 500 published no test report" in result.stderr
        assert "No failed tests" not in result.output


# ── ci coverage ──────────────────────────────────────────────────────


class TestCICoverage:
    @pytest.mark.parametrize(("floor", "precision", "module_floor"), [(99.8, 1, 0), (100, 0, 0), (90, 1, 99.75)])
    def test_a_near_miss_exits_unsuccessfully_in_json(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, floor: float, precision: int, module_floor: float
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").write_text(
            f"[tool.coverage.report]\nfail_under = {floor}\nprecision = {precision}\n"
            f'[tool.teatree.coverage]\nper_module_floors = [{{path = "sample.py", floor = {module_floor}}}]\n'
        )
        source = tmp_path / "sample.py"
        source.write_text("answer = 42\n" * 200)
        data = CoverageData(basename=str(tmp_path / ".coverage"))
        data.add_lines({str(source): set(range(1, 200))})
        data.write()

        result = runner.invoke(app, ["ci", "coverage", "--json"])

        payload = json.loads(result.stdout)
        assert payload["overall_percent"] == pytest.approx(99.5)
        assert payload["overall_floor"] == floor
        assert payload["modules"] == [{"path": "sample.py", "floor": module_floor, "percent": 99.5}]
        assert payload["passes"] is False
        assert result.exit_code == 1

    @pytest.mark.parametrize("relative_files", [False, True])
    def test_selected_project_owns_its_module_paths_and_report_filters(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, relative_files: bool
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").write_text('[tool.coverage.report]\nomit = ["*selected.py"]\n')
        project = tmp_path / "project"
        project.mkdir()
        config = project / "pyproject.toml"
        config.write_text(
            '[tool.coverage.report]\nfail_under = 100\nomit = ["*ignored.py"]\n[tool.teatree.coverage]\nper_module_floors = [{path = "selected.py", floor = 100}]\n'
        )
        selected, ignored = project / "selected.py", project / "ignored.py"
        for source in (selected, ignored):
            source.write_text("first = 1\nsecond = 2\n")
        artifact = project / ".coverage"
        data = CoverageData(basename=str(artifact))
        data.add_lines(
            {
                (selected.name if relative_files else str(selected)): {1, 2},
                (ignored.name if relative_files else str(ignored)): {1},
            }
        )
        data.write()

        result = runner.invoke(
            app, ["ci", "coverage", "--json", "--pyproject", str(config), "--coverage-file", str(artifact)]
        )

        payload = json.loads(result.stdout)
        assert payload["overall_percent"] == 100
        assert payload["modules"] == [{"path": "selected.py", "floor": 100, "percent": 100}]
        assert payload["passes"] is True
        assert result.exit_code == 0

    def test_a_corrupt_measurement_still_returns_a_machine_readable_failure(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").write_text("[tool.coverage.report]\nfail_under = 95\n")
        (tmp_path / ".coverage").write_bytes(b"not a coverage database")

        result = runner.invoke(app, ["ci", "coverage", "--json"])

        payload = json.loads(result.stdout)
        assert payload["overall_percent"] is None
        assert payload["passes"] is False
        assert result.exit_code == 1

    def test_prints_floor_when_no_coverage_file(self, monkeypatch, tmp_path):
        """When .coverage is absent, print the configured floor and exit non-zero."""
        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").write_text(
            "[tool.coverage.report]\nfail_under = 93\n",
            encoding="utf-8",
        )
        result = runner.invoke(app, ["ci", "coverage"])
        assert "Coverage floor" in result.output
        assert "93" in result.output
        assert "not measured" in result.output.lower() or "no .coverage" in result.output.lower()
        assert result.exit_code == 1

    def test_passes_when_overall_above_floor(self, monkeypatch, tmp_path):
        """When the report passes, command exits 0."""
        import teatree.cli.ci as ci_mod
        from teatree.utils.coverage_floor import CoverageReport

        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").write_text(
            "[tool.coverage.report]\nfail_under = 93\n",
            encoding="utf-8",
        )
        fake = CoverageReport(overall_percent=95.5, overall_floor=93, module_results=[])
        with patch.object(ci_mod, "measure_coverage", return_value=fake):
            result = runner.invoke(app, ["ci", "coverage"])
        assert result.exit_code == 0
        assert "95.5" in result.output
        assert "93" in result.output

    def test_fails_when_overall_below_floor(self, monkeypatch, tmp_path):
        import teatree.cli.ci as ci_mod
        from teatree.utils.coverage_floor import CoverageReport

        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").write_text(
            "[tool.coverage.report]\nfail_under = 93\n",
            encoding="utf-8",
        )
        fake = CoverageReport(overall_percent=80.0, overall_floor=93, module_results=[])
        with patch.object(ci_mod, "measure_coverage", return_value=fake):
            result = runner.invoke(app, ["ci", "coverage"])
        assert result.exit_code == 1

    def test_fails_when_module_below_floor(self, monkeypatch, tmp_path):
        import teatree.cli.ci as ci_mod
        from teatree.utils.coverage_floor import CoverageReport, ModuleCoverage

        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").write_text(
            "[tool.coverage.report]\nfail_under = 93\n",
            encoding="utf-8",
        )
        fake = CoverageReport(
            overall_percent=95.0,
            overall_floor=93,
            module_results=[ModuleCoverage(path="src/teatree/loop/persistence.py", floor=80, percent=50.0)],
        )
        with patch.object(ci_mod, "measure_coverage", return_value=fake):
            result = runner.invoke(app, ["ci", "coverage"])
        assert result.exit_code == 1
        assert "persistence.py" in result.output
        assert "50" in result.output

    def test_json_output(self, monkeypatch, tmp_path):
        import teatree.cli.ci as ci_mod
        from teatree.utils.coverage_floor import CoverageReport, ModuleCoverage

        monkeypatch.chdir(tmp_path)
        (tmp_path / "pyproject.toml").write_text(
            "[tool.coverage.report]\nfail_under = 93\n",
            encoding="utf-8",
        )
        fake = CoverageReport(
            overall_percent=95.0,
            overall_floor=93,
            module_results=[ModuleCoverage(path="x.py", floor=80, percent=85.0)],
        )
        with patch.object(ci_mod, "measure_coverage", return_value=fake):
            result = runner.invoke(app, ["ci", "coverage", "--json"])
        assert result.exit_code == 0
        # Read stdout (not .output): Click 8.3 mixes stderr into .output, and
        # any stderr (e.g. a deprecation warning) would break json.loads.
        data = json.loads(result.stdout)
        assert data["overall_percent"] == pytest.approx(95.0)
        assert data["overall_floor"] == 93
        assert data["modules"][0]["path"] == "x.py"
