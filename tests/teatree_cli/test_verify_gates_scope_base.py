"""``t3 tool verify-gates`` scopes its filename hooks to what the branch changed since its own base."""

from collections.abc import Iterator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from click.testing import Result
from typer.testing import CliRunner

from teatree.cli import app
from teatree.utils.git_branch import DIFF_BASE_CONFIG_KEY, DIFF_BASE_ENV
from tests._git_repo import make_git_repo, run_git

runner = CliRunner()

_WHOLE_TREE = "whole tree"


@pytest.fixture
def prek(monkeypatch: pytest.MonkeyPatch) -> Iterator[MagicMock]:
    """A healthy gate host whose prek stages all pass without running."""
    monkeypatch.delenv(DIFF_BASE_ENV, raising=False)
    with (
        patch("teatree.cli.verify_gates.write_gate_receipt"),
        patch("teatree.cli.verify_gates._prek_available", return_value=True),
        patch("teatree.cli.verify_gates._timeout_available", return_value=True),
        patch("teatree.cli.verify_gates._resource_refusal", return_value=""),
        patch("teatree.cli.verify_gates.run_streamed", return_value=0) as run,
    ):
        yield run


def _scopes(run: MagicMock) -> set[str]:
    """What the prek stages were told to grade: the listed files, or the whole tree."""
    scopes: set[str] = set()
    for call in run.call_args_list:
        command = list(call.args[0])
        if "--all-files" in command:
            scopes.add(_WHOLE_TREE)
            continue
        files = command[command.index("--files") + 1 :]
        scopes.add(" ".join(files[: files.index("--hook-stage")] if "--hook-stage" in files else files))
    return scopes


def _text(result: Result) -> str:
    try:
        return result.output + result.stderr
    except ValueError:
        return result.output


def _commit(repo: Path, path: str) -> None:
    target = repo / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x = 1\n", encoding="utf-8")
    run_git(repo, "add", path)
    run_git(repo, "commit", "-q", "-m", f"add {path}")


def _verify(checkout: Path) -> Result:
    return runner.invoke(app, ["tool", "verify-gates", "--repo", str(checkout)])


@pytest.fixture
def origin(tmp_path: Path) -> Path:
    """A remote whose default branch is ``master`` and that has no ``main``."""
    remote = make_git_repo(tmp_path / "origin", default_branch="master")
    for name in ("models", "serializers", "urls"):
        _commit(remote, f"app/{name}.py")
    return remote


@pytest.fixture
def ticket_checkout(tmp_path: Path, origin: Path) -> Path:
    """A ticket branch that changed one file since ``master``."""
    clone = tmp_path / "clone"
    run_git(tmp_path, "clone", "-q", str(origin), str(clone))
    run_git(clone, "checkout", "-q", "-b", "ticket")
    _commit(clone, "app/views.py")
    return clone


class TestTheScopeIsWhatTheBranchChangedSinceItsOwnBase:
    def test_a_master_default_checkout_grades_only_what_the_ticket_changed(
        self, ticket_checkout: Path, prek: MagicMock
    ) -> None:
        result = _verify(ticket_checkout)

        assert result.exit_code == 0, _text(result)
        assert _scopes(prek) == {"app/views.py"}
        assert "verify-gates: scope: 1 changed file(s)" in _text(result)

    def test_a_checkout_whose_remote_head_is_unset_still_finds_its_base(
        self, ticket_checkout: Path, prek: MagicMock
    ) -> None:
        run_git(ticket_checkout, "remote", "set-head", "origin", "--delete")

        result = _verify(ticket_checkout)

        assert result.exit_code == 0, _text(result)
        assert _scopes(prek) == {"app/views.py"}

    def test_a_declared_target_branch_is_the_base(self, tmp_path: Path, origin: Path, prek: MagicMock) -> None:
        run_git(origin, "checkout", "-q", "-b", "integration")
        _commit(origin, "app/landed_on_integration.py")
        run_git(origin, "checkout", "-q", "master")
        clone = tmp_path / "clone"
        run_git(tmp_path, "clone", "-q", str(origin), str(clone))
        run_git(clone, "checkout", "-q", "-b", "ticket", "origin/integration")
        run_git(clone, "config", DIFF_BASE_CONFIG_KEY, "integration")
        _commit(clone, "app/views.py")

        result = _verify(clone)

        assert result.exit_code == 0, _text(result)
        assert _scopes(prek) == {"app/views.py"}

    def test_a_checkout_with_no_base_to_measure_against_grades_the_whole_tree(
        self, tmp_path: Path, prek: MagicMock
    ) -> None:
        checkout = make_git_repo(tmp_path / "no-remote")
        run_git(checkout, "checkout", "-q", "-b", "ticket")
        _commit(checkout, "app/views.py")

        result = _verify(checkout)

        assert result.exit_code == 0, _text(result)
        assert _scopes(prek) == {_WHOLE_TREE}
        assert "diff unavailable" in _text(result)
