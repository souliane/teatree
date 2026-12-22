"""``t3 tool affected-tests`` — the CLI surface for the selector."""

import json
from pathlib import Path
from unittest.mock import patch

import pytest
from typer.testing import CliRunner

from teatree.cli import app
from teatree.quality.affected_tests import FORCE_KEEP_PLUGIN, Selection, SelectionReason
from tests._git_repo import make_git_repo, run_git

runner = CliRunner()

_SCOPED = Selection(
    full=False,
    reason="scoped to the diff — no FULL trigger",
    base_ref="origin/main",
    force_keep=("tests/quality", "tests/teatree_core/test_session.py"),
    doctest_targets=("src/teatree/core/session.py",),
    reasons=(
        SelectionReason(
            test="tests/teatree_core/test_session.py",
            kind="mirror",
            chain=("mirror path of teatree.core.session",),
        ),
    ),
    changed_src=("src/teatree/core/session.py",),
    scenarios=("alpha",),
    surface_keep=("tests/eval_replay/test_x.py",),
)
_FULL = Selection(full=True, reason="conftest changes doctest/fixture semantics tree-wide (tests/conftest.py)")


class TestOutputModes:
    def test_default_prints_human_report(self) -> None:
        with patch("teatree.cli.affected_tests_tools.build_selection", return_value=_SCOPED):
            result = runner.invoke(app, ["tool", "affected-tests"])
        assert result.exit_code == 0
        assert "affected-tests: SCOPED" in result.output
        assert "reason:" in result.output

    def test_json_emits_selection(self) -> None:
        with patch("teatree.cli.affected_tests_tools.build_selection", return_value=_SCOPED):
            result = runner.invoke(app, ["tool", "affected-tests", "--json"])
        assert result.exit_code == 0
        payload = json.loads(result.output)
        assert payload["full"] is False
        assert "tests/teatree_core/test_session.py" in payload["force_keep"]
        assert "--tach" in payload["pytest_args"]
        assert "tach_advisory" not in payload  # the advisory scaffolding is gone
        assert payload["scenarios"] == ["alpha"]
        assert payload["surface_keep"] == ["tests/eval_replay/test_x.py"]

    def test_pytest_args_activates_the_plugin(self) -> None:
        with patch("teatree.cli.affected_tests_tools.build_selection", return_value=_SCOPED):
            result = runner.invoke(app, ["tool", "affected-tests", "--pytest-args"])
        assert result.exit_code == 0
        assert "--tach" in result.output
        assert FORCE_KEEP_PLUGIN in result.output

    def test_explain_traces_a_force_kept_test(self) -> None:
        with patch("teatree.cli.affected_tests_tools.build_selection", return_value=_SCOPED):
            result = runner.invoke(app, ["tool", "affected-tests", "--explain", "tests/teatree_core/test_session.py"])
        assert result.exit_code == 0
        assert "mirror path of teatree.core.session" in result.output

    def test_explain_all_lists_every_force_kept_test(self) -> None:
        with patch("teatree.cli.affected_tests_tools.build_selection", return_value=_SCOPED):
            result = runner.invoke(app, ["tool", "affected-tests", "--explain", "all"])
        assert result.exit_code == 0
        assert "tests/teatree_core/test_session.py [mirror]" in result.output

    def test_full_report_names_the_trigger(self) -> None:
        with patch("teatree.cli.affected_tests_tools.build_selection", return_value=_FULL):
            result = runner.invoke(app, ["tool", "affected-tests"])
        assert result.exit_code == 0
        assert "affected-tests: FULL" in result.output
        assert "conftest" in result.output

    def test_full_pytest_args_has_no_tach_flag(self) -> None:
        # A FULL verdict runs the whole suite with the plugin off.
        with patch("teatree.cli.affected_tests_tools.build_selection", return_value=_FULL):
            result = runner.invoke(app, ["tool", "affected-tests", "--pytest-args"])
        assert result.exit_code == 0
        assert "--tach" not in result.output

    def test_never_exits_non_zero(self) -> None:
        with patch("teatree.cli.affected_tests_tools.build_selection", return_value=_FULL):
            result = runner.invoke(app, ["tool", "affected-tests", "--pytest-args"])
        assert result.exit_code == 0


class TestAffectedTestsFollowsTheInvocationCwd:
    """The containerized process cwd is the container WORKDIR, not the operator's.

    Selecting against ``Path.cwd()`` built a selection for whatever checkout happened to
    be mounted at WORKDIR.
    """

    def test_declared_invocation_cwd_is_passed_to_build_selection(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        declared = tmp_path / "declared"
        declared.mkdir()
        monkeypatch.setenv("FACTORY_INVOCATION_CWD", str(declared))

        with patch("teatree.cli.affected_tests_tools.build_selection", return_value=_SCOPED) as build:
            result = runner.invoke(app, ["tool", "affected-tests"])

        assert result.exit_code == 0
        assert build.call_args.args[0] == declared

    def test_an_explicit_repo_still_wins_over_the_declared_cwd(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Control: the declaration is a DEFAULT, never an override of what the caller asked."""
        declared = tmp_path / "declared"
        declared.mkdir()
        explicit = tmp_path / "explicit"
        explicit.mkdir()
        monkeypatch.setenv("FACTORY_INVOCATION_CWD", str(declared))

        with patch("teatree.cli.affected_tests_tools.build_selection", return_value=_SCOPED) as build:
            result = runner.invoke(app, ["tool", "affected-tests", "--repo", str(explicit)])

        assert result.exit_code == 0
        assert build.call_args.args[0] == explicit

    def test_no_declaration_falls_back_to_the_process_cwd(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Control: a host-native run is byte-identical to the earlier behaviour."""
        monkeypatch.delenv("FACTORY_INVOCATION_CWD", raising=False)

        with patch("teatree.cli.affected_tests_tools.build_selection", return_value=_SCOPED) as build:
            result = runner.invoke(app, ["tool", "affected-tests"])

        assert result.exit_code == 0
        assert build.call_args.args[0] == Path.cwd()


class TestAffectedTestsReadsTheSurfaceMap:
    """The command reads ``evals/surface_map.yaml`` from the repo it selects for, as one more selection input."""

    _MAP = "behaviour: ['skills/**/*.md']\ngraders: ['src/teatree/eval/**/*.py']\nmapped: []\nuncovered: []\n"

    def _selection(self, tmp_path: Path, map_text: str | None, changed: str) -> dict[str, object]:
        repo = make_git_repo(tmp_path / "repo")
        for name in ("skills/zz-new/SKILL.md", "docs/a.md"):
            (repo / name).parent.mkdir(parents=True, exist_ok=True)
            (repo / name).write_text("base\n", encoding="utf-8")
        if map_text is not None:
            (repo / "evals").mkdir()
            (repo / "evals/surface_map.yaml").write_text(map_text, encoding="utf-8")
        (repo / "tests").mkdir()
        (repo / "tests/__init__.py").write_text("", encoding="utf-8")
        (repo / ".gitignore").write_text("isolated-data/\n", encoding="utf-8")
        run_git(repo, "add", "-A")
        run_git(repo, "commit", "-qm", "base")
        run_git(repo, "checkout", "-q", "-b", "work")
        (repo / changed).write_text("changed\n", encoding="utf-8")
        run_git(repo, "commit", "-qam", "edit")

        result = runner.invoke(app, ["tool", "affected-tests", "--json", "--repo", str(repo), "--base", "main"])

        assert result.exit_code == 0, result.output
        return json.loads(result.output)

    def test_a_behaviour_path_with_no_entry_selects_the_full_lane(self, tmp_path: Path) -> None:
        payload = self._selection(tmp_path, self._MAP, "skills/zz-new/SKILL.md")

        assert payload["full"] is True
        assert "skills/zz-new/SKILL.md has no surface-map entry" in str(payload["reason"])

    def test_a_change_confined_to_documents_stays_scoped_and_selects_no_scenario(self, tmp_path: Path) -> None:
        payload = self._selection(tmp_path, self._MAP, "docs/a.md")

        assert payload["full"] is False
        assert payload["scenarios"] == []
        assert payload["surface_keep"] == []
