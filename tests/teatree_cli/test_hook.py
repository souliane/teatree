"""``t3 hook`` runs a portable gate by name in the current repository and passes its exit code through."""

from pathlib import Path

import pytest
from typer.testing import CliRunner

from teatree.cli import app
from teatree.hooks.portable import PORTABLE_HOOKS
from tests._git_repo import make_git_repo, run_git


@pytest.fixture
def repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    repo = make_git_repo(tmp_path / "repo")
    monkeypatch.chdir(repo)
    return repo


def test_list_names_every_portable_hook() -> None:
    result = CliRunner().invoke(app, ["hook", "list"])

    assert result.exit_code == 0, result.output
    assert all(name in result.output for name in PORTABLE_HOOKS)


def test_a_python_gate_passes_on_a_clean_stage(repository: Path) -> None:
    result = CliRunner().invoke(app, ["hook", "run", "check_pr_body_stray"])

    assert result.exit_code == 0, result.output


def test_a_python_gate_refusal_is_the_commands_exit_code(repository: Path) -> None:
    (repository / "pr-body.md").write_text("feat: summary\n", encoding="utf-8")
    run_git(repository, "add", "pr-body.md")

    result = CliRunner().invoke(app, ["hook", "run", "check_pr_body_stray"])

    assert result.exit_code == 1, result.output


def test_a_name_that_is_not_portable_is_refused_with_the_list(repository: Path) -> None:
    result = CliRunner().invoke(app, ["hook", "run", "check_blueprint_sync"])

    assert result.exit_code == 2
    assert "is not a portable hook" in result.output
    assert "check_module_health" in result.output
