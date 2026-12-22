"""The built-in overlay runs the instance's one declared e2e suite, and clones a declared repository it lacks."""

from dataclasses import replace

import pytest

from teatree.config.e2e_repo import E2ERepo
from teatree.seam_default.overlay import DefaultOverlay
from tests._followup_forge_kit import CLIENT

SUITE = E2ERepo(name="example-client", url="https://gitlab.com/example-group/example-client.git", branch="master")

pytestmark = pytest.mark.usefixtures("factory_scene")


def _declare_suites(monkeypatch: pytest.MonkeyPatch, *suites: E2ERepo) -> None:
    monkeypatch.setattr("teatree.seam_default.e2e_repo.load_e2e_repos", lambda: list(suites))


class TestTheDeclaredSuite:
    def test_the_one_declared_suite_runs_externally_from_its_repository(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _declare_suites(monkeypatch, SUITE)

        assert DefaultOverlay().get_e2e_config() == {
            "runner": "external",
            "project_path": CLIENT,
            "url": SUITE.url,
            "ref": "master",
            "e2e_dir": "e2e",
        }

    def test_a_pytest_suite_inside_its_repository_runs_there_with_its_own_settings(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        suite = {"runner": "project", "e2e_dir": "e2e/shop", "settings_module": "e2e.settings", "pytest_args": "-n0"}
        _declare_suites(monkeypatch, replace(SUITE, **suite))

        assert DefaultOverlay().get_e2e_config() == {
            **suite,
            "test_dir": "e2e/shop",
            "project_path": CLIENT,
            "url": SUITE.url,
            "ref": "master",
        }

    def test_no_declared_suite_leaves_the_overlay_without_one(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _declare_suites(monkeypatch)

        assert DefaultOverlay().get_e2e_config() == {}

    def test_two_declared_suites_leave_the_choice_to_the_run(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _declare_suites(
            monkeypatch, SUITE, E2ERepo(name="example-product", url="https://example.invalid/p.git", branch="main")
        )

        assert DefaultOverlay().get_e2e_config() == {}

    def test_a_suite_the_repository_table_does_not_name_has_no_project_path(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _declare_suites(monkeypatch, E2ERepo(name="elsewhere", url="https://example.invalid/e.git", branch="main"))

        config = DefaultOverlay().get_e2e_config()

        assert config["runner"] == "external"
        assert "project_path" not in config


class TestCloneUrl:
    def test_a_declared_repository_clones_from_its_project_path_without_a_credential(self) -> None:
        assert DefaultOverlay().repo_clone_url("example-client") == f"https://gitlab.com/{CLIENT}.git"

    def test_a_repository_the_table_does_not_name_has_no_remote(self) -> None:
        assert DefaultOverlay().repo_clone_url("not-declared") == ""
