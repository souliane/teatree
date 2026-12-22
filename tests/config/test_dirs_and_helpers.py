"""Directory resolution, data/logging helpers and e2e-repo config.

Covers ``worktree_root`` (the default),
``clone_root``, ``get_data_dir``, ``default_logging``, ``_extract_settings_module``
and ``load_e2e_repos`` (DB-home ``e2e_repos`` registry).

Integration-first per the Test-Writing Doctrine: a real on-disk ``manage.py`` and the
committed control store (``control_store``) the cold path reads.
"""

import io
import logging.config
from pathlib import Path

import httpx
import pytest

from teatree.config import (
    E2ERepo,
    _extract_settings_module,
    clone_root,
    default_logging,
    get_data_dir,
    load_e2e_repos,
    worktree_root,
)
from tests._control_store import ControlStore
from tests._logging_state import logging_tree_restored


class TestWorktreeRoot:
    def test_is_the_per_overlay_default(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("T3_OVERLAY_NAME", "myoverlay")

        assert worktree_root() == Path.home() / "workspace" / "t3-workspaces" / "myoverlay"


class TestCloneRoot:
    """The CLONE root (``~/workspace``) is DISTINCT from the per-overlay worktree root."""

    def test_returns_path_from_env(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("T3_WORKSPACE_DIR", "/from/env/clones")
        assert clone_root() == Path("/from/env/clones")

    def test_a_django_setting_of_the_same_name_is_not_read(self, settings, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("T3_WORKSPACE_DIR", raising=False)
        settings.T3_WORKSPACE_DIR = "/from/django/clones"
        assert clone_root() == Path.home() / "workspace"


def test_get_data_dir_creates_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.paths.DATA_DIR", tmp_path / "data")
    result = get_data_dir("test-namespace")
    assert result == tmp_path / "data" / "test-namespace"
    assert result.is_dir()


# ── default_logging ───────────────────────────────────────────────────


def test_default_logging_returns_dict(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.paths.DATA_DIR", tmp_path / "data")
    config = default_logging("test-ns")
    assert config["version"] == 1
    assert "file" in config["handlers"]
    assert "console" in config["handlers"]
    log_dir = tmp_path / "data" / "test-ns" / "logs"
    assert log_dir.is_dir()


def test_default_logging_keeps_httpx_request_lines_off_every_handler(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("teatree.paths.DATA_DIR", tmp_path / "data")
    config = default_logging("test-ns")
    console = io.StringIO()
    config["handlers"]["console"] = {"class": "logging.StreamHandler", "stream": console, "formatter": "verbose"}
    with logging_tree_restored():
        logging.config.dictConfig(config)
        with httpx.Client(transport=httpx.MockTransport(lambda _request: httpx.Response(200))) as client:
            client.get("https://api.notion.com/v1/users/me")

    saved = (tmp_path / "data" / "test-ns" / "logs").glob("teatree-*.log")
    logged = console.getvalue() + "".join(path.read_text() for path in saved)
    assert "HTTP Request" not in logged


# ── _extract_settings_module ──────────────────────────────────────────


def test_extract_settings_module_found(tmp_path: Path) -> None:
    manage_py = tmp_path / "manage.py"
    manage_py.write_text('os.environ.setdefault("DJANGO_SETTINGS_MODULE", "myapp.settings")\n')
    assert _extract_settings_module(manage_py) == "myapp.settings"


def test_extract_settings_module_not_found(tmp_path: Path) -> None:
    manage_py = tmp_path / "manage.py"
    manage_py.write_text("#!/usr/bin/env python\npass\n")
    assert _extract_settings_module(manage_py) == ""


def test_load_e2e_repos_from_db_registry(control_store: ControlStore) -> None:
    control_store.set_setting(
        "e2e_repos",
        {
            "demo-svc": {
                "url": "git@example.com:org/svc-demo.git",
                "branch": "ac/demo-e2e",
                "e2e_dir": "e2e",
            }
        },
    )
    repos = load_e2e_repos()
    assert len(repos) == 1
    assert repos[0].name == "demo-svc"
    assert repos[0].url == "git@example.com:org/svc-demo.git"
    assert repos[0].branch == "ac/demo-e2e"
    assert repos[0].e2e_dir == "e2e"


def test_a_pytest_suite_declares_its_runner_settings_and_arguments(control_store: ControlStore) -> None:
    suite = {"runner": "project", "settings_module": "e2e.settings", "pytest_args": "-n0"}
    control_store.set_setting(
        "e2e_repos", {"shop": {"url": "https://github.com/acme/shop.git", "branch": "main", **suite}}
    )

    (repo,) = load_e2e_repos()

    assert (repo.runner, repo.settings_module, repo.pytest_args) == ("project", "e2e.settings", "-n0")


def test_load_e2e_repos_missing_registry(control_store: ControlStore) -> None:
    control_store.set_setting("overlays", {"x": {"class": "x.settings"}})
    assert load_e2e_repos() == []


def test_load_e2e_repos_default_e2e_dir(control_store: ControlStore) -> None:
    control_store.set_setting(
        "e2e_repos", {"my-service": {"url": "git@github.com:org/my-service.git", "branch": "feature/e2e"}}
    )
    repos = load_e2e_repos()
    assert repos[0].e2e_dir == "e2e"


def test_load_e2e_repos_multiple(control_store: ControlStore) -> None:
    control_store.set_setting(
        "e2e_repos",
        {
            "service-a": {"url": "git@github.com:org/service-a.git", "branch": "main"},
            "service-b": {
                "url": "git@github.com:org/service-b.git",
                "branch": "feature/tests",
                "e2e_dir": "playwright",
            },
        },
    )
    repos = load_e2e_repos()
    by_name = {r.name: r for r in repos}
    assert set(by_name) == {"service-a", "service-b"}
    assert by_name["service-b"].e2e_dir == "playwright"


def test_load_e2e_repos_with_no_control_database() -> None:
    assert load_e2e_repos() == []


def test_e2e_repo_is_dataclass() -> None:
    repo = E2ERepo(name="x", url="u", branch="b")
    assert repo.name == "x"
    assert repo.e2e_dir == "e2e"  # default
