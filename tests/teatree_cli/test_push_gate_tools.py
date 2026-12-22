"""Tests for cli/push_gate_tools.py — the ``t3 tool push-gate`` surface."""

import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase
from typer.testing import CliRunner

from teatree.cli import app
from teatree.core.models import PlanArtifact, Session, Task, Ticket, Worktree
from teatree.db.postgres.base import ControlDatabaseUnsetError
from teatree.quality.brief_constraints import ConstraintViolation
from teatree.quality.push_gate import PushGatePlan, PushGateResult
from tests._git_repo import make_git_repo, run_git

runner = CliRunner()


class TestWorktreeBrief(TestCase):
    def test_push_checks_later_task_limit_against_its_own_round(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = make_git_repo(Path(raw))
            base = run_git(repo, "rev-parse", "HEAD")
            migration = repo / "src/teatree/core/migrations/0002_prior.py"
            migration.parent.mkdir(parents=True)
            migration.write_text("# prior migration\n")
            run_git(repo, "add", ".")
            run_git(repo, "commit", "-qm", "prior migration")
            round_start = run_git(repo, "rev-parse", "HEAD")
            (repo / "README.md").write_text("later round\n")
            ticket = Ticket.objects.create()
            Worktree.objects.create(
                ticket=ticket, repo_path=str(repo), branch="main", extra={"worktree_path": str(repo)}
            )
            PlanArtifact.objects.create(ticket=ticket, plan_text="Add a migration.")
            task = Task.objects.create(
                ticket=ticket,
                session=Session.objects.create(ticket=ticket),
                phase="coding",
                status=Task.Status.COMPLETED,
                execution_reason="No migration this round.",
            )
            ticket.merge_extra(merge_into_dicts={"brief_start_heads": {str(task.pk): round_start}})
            clean = PushGateResult(
                ok=True, doctest_ok=True, astgrep_findings=(), astgrep_deferred=False, notes=(), exit_code=0
            )
            with (
                patch("pathlib.Path.cwd", return_value=repo),
                patch("teatree.cli.push_gate_tools.resolve_plan", return_value=_SCOPED),
                patch("teatree.cli.push_gate_tools.run_push_gate", return_value=clean),
            ):
                result = runner.invoke(app, ["tool", "push-gate", "--run", "--base", base])
            assert result.exit_code == 0, result.output


_SCOPED = PushGatePlan(
    is_full=False,
    reason="scoped to the diff — no FULL trigger",
    doctest_targets=(Path("src/teatree/core/session.py"),),
    astgrep_scope=(Path("src/teatree/core/session.py"),),
)


class TestPlanModes:
    def test_default_prints_human_report(self) -> None:
        with (
            patch("teatree.cli.push_gate_tools.resolve_plan", return_value=_SCOPED),
        ):
            result = runner.invoke(app, ["tool", "push-gate"])
        assert result.exit_code == 0
        assert "push-gate: SCOPED" in result.output
        assert "reason:" in result.output

    def test_json_emits_plan(self) -> None:
        with (
            patch("teatree.cli.push_gate_tools.resolve_plan", return_value=_SCOPED),
        ):
            result = runner.invoke(app, ["tool", "push-gate", "--json"])
        assert result.exit_code == 0
        assert '"is_full": false' in result.output
        assert "src/teatree/core/session.py" in result.output

    def test_emit_cmd_prints_doctest_command_and_scope(self) -> None:
        with (
            patch("teatree.cli.push_gate_tools.resolve_plan", return_value=_SCOPED),
        ):
            result = runner.invoke(app, ["tool", "push-gate", "--emit-cmd"])
        assert result.exit_code == 0
        assert "--doctest-modules src/teatree/core/session.py" in result.output
        assert "ast-grep scope:" in result.output
        # The printed reproduction must strip the variable the gate's own
        # child strips, or it reproduces a different run than the one that failed.
        assert "-uDJANGO_SETTINGS_MODULE" in result.output

    def test_emit_cmd_refuses_to_print_a_runnable_command_with_no_targets(self) -> None:
        empty = PushGatePlan(
            is_full=False,
            reason="no src module changed",
            doctest_targets=(),
            astgrep_scope=(),
        )
        with (
            patch("teatree.cli.push_gate_tools.resolve_plan", return_value=empty),
        ):
            result = runner.invoke(app, ["tool", "push-gate", "--emit-cmd"])
        assert result.exit_code == 0
        assert "--doctest-modules" not in result.output, "a bare command would fall back to pytest's own testpaths"
        assert "none" in result.output


class TestRunMode:
    def test_plain_word_constraint_refuses_before_doctest(self) -> None:
        with (
            patch("teatree.cli.push_gate_tools.resolve_plan", return_value=_SCOPED),
            patch(
                "teatree.cli.push_gate_tools._constraint_violations",
                return_value=(ConstraintViolation("no_migration", "0002.py", "migration changed: 0002.py"),),
            ),
            patch("teatree.cli.push_gate_tools.run_push_gate") as sweep,
        ):
            result = runner.invoke(app, ["tool", "push-gate", "--run"])
        assert result.exit_code == 1
        assert "brief constraint FAILED (no_migration)" in result.output
        sweep.assert_not_called()

    def test_run_exit_zero_when_clean(self) -> None:
        ok = PushGateResult(
            ok=True,
            doctest_ok=True,
            astgrep_findings=(),
            astgrep_deferred=False,
            notes=("clean",),
            exit_code=0,
        )
        with (
            patch("teatree.cli.push_gate_tools.resolve_plan", return_value=_SCOPED),
            patch("teatree.cli.push_gate_tools.run_push_gate", return_value=ok),
            patch("teatree.cli.push_gate_tools._constraint_violations", return_value=()),
        ):
            result = runner.invoke(app, ["tool", "push-gate", "--run"])
        assert result.exit_code == 0
        assert "ast-grep: CLEAN" in result.output

    def test_run_with_no_control_database_named_leaves_the_brief_constraints_to_the_merge_gate(self) -> None:
        ok = PushGateResult(
            ok=True,
            doctest_ok=True,
            astgrep_findings=(),
            astgrep_deferred=False,
            notes=(),
            exit_code=0,
        )
        with (
            patch("teatree.cli.push_gate_tools.resolve_plan", return_value=_SCOPED),
            patch("teatree.cli.push_gate_tools.run_push_gate", return_value=ok) as sweep,
            patch("teatree.cli.push_gate_tools._ticket_for_worktree", side_effect=ControlDatabaseUnsetError()),
        ):
            result = runner.invoke(app, ["tool", "push-gate", "--run"])

        assert result.exit_code == 0
        assert "not checked here, where no control database is named; the merge gate checks them" in result.output
        sweep.assert_called_once()

    def test_run_reports_no_rules_as_a_distinct_failure(self) -> None:
        no_rules = PushGateResult(
            ok=False,
            doctest_ok=True,
            astgrep_findings=(),
            astgrep_deferred=False,
            notes=("FAILED: no blocking rules declared",),
            exit_code=1,
            astgrep_rules_present=False,
        )
        with (
            patch("teatree.cli.push_gate_tools.resolve_plan", return_value=_SCOPED),
            patch("teatree.cli.push_gate_tools.run_push_gate", return_value=no_rules),
            patch("teatree.cli.push_gate_tools._constraint_violations", return_value=()),
        ):
            result = runner.invoke(app, ["tool", "push-gate", "--run"])
        assert result.exit_code == 1
        assert "ast-grep: NO_RULES" in result.output

    def test_run_exit_nonzero_on_finding(self) -> None:
        finding = {"check_id": "x", "path": "src/teatree/a.py", "start": {"line": 3}}
        bad = PushGateResult(
            ok=False,
            doctest_ok=True,
            astgrep_findings=(finding,),
            astgrep_deferred=False,
            notes=("bad",),
            exit_code=1,
        )
        with (
            patch("teatree.cli.push_gate_tools.resolve_plan", return_value=_SCOPED),
            patch("teatree.cli.push_gate_tools.run_push_gate", return_value=bad),
            patch("teatree.cli.push_gate_tools._constraint_violations", return_value=()),
        ):
            result = runner.invoke(app, ["tool", "push-gate", "--run"])
        assert result.exit_code == 1
        assert "src/teatree/a.py:3" in result.output

    def test_run_preserves_a_signal_style_exit_from_the_doctest_sweep(self) -> None:
        aborted = PushGateResult(
            ok=False,
            doctest_ok=False,
            astgrep_findings=(),
            astgrep_deferred=False,
            notes=("doctest process exited -9",),
            exit_code=137,
        )
        with (
            patch("teatree.cli.push_gate_tools.resolve_plan", return_value=_SCOPED),
            patch("teatree.cli.push_gate_tools.run_push_gate", return_value=aborted),
            patch("teatree.cli.push_gate_tools._constraint_violations", return_value=()),
        ):
            result = runner.invoke(app, ["tool", "push-gate", "--run"])

        assert result.exit_code == 137

    @pytest.mark.parametrize(
        ("source", "scope", "doctest", "scan", "exit_code"),
        [
            ("", False, "NO_TARGETS", "NO_TARGETS", 0),
            ("answer = 42", True, "NO_TESTS", "CLEAN", 0),
            ('"""\n>>> 2 + 2\n5\n"""', True, "FAILED", "CLEAN", 1),
            ('"""\n>>> 2 + 2\n4\n"""\nlen(())', True, "COMPLETED", "FAILED", 1),
            ('"""\n>>> 2 + 2  # doctest: +SKIP\n5\n"""', True, "COMPLETED", "CLEAN", 0),
        ],
    )
    def test_run_reports_what_each_engine_measured(
        self,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
        source: str,
        scope: bool,
        doctest: str,
        scan: str,
        exit_code: int,
    ) -> None:
        module = Path("stage_probe.py")
        (tmp_path / module).write_text(source)
        rules = tmp_path / ".ast-grep" / "blocking"
        rules.mkdir(parents=True)
        (rules.parent / "sgconfig.yml").write_text("ruleDirs: [blocking]\n")
        (rules / "probe.yml").write_text(
            "id: blocked-call\nlanguage: python\nseverity: error\nrule:\n  pattern: len(())\n"
        )
        paths = (module,) if scope else ()
        scan_paths = (*paths, Path("missing_probe.py")) if scan == "FAILED" else paths
        plan = PushGatePlan(is_full=False, reason="test diff", doctest_targets=paths, astgrep_scope=scan_paths)
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
        with (
            patch("teatree.quality.push_gate.pytest_prefix", return_value=[sys.executable, "-m", "pytest"]),
            patch("teatree.cli.push_gate_tools.resolve_plan", return_value=plan),
            patch("teatree.cli.push_gate_tools._constraint_violations", return_value=()),
        ):
            result = runner.invoke(app, ["tool", "push-gate", "--run"])
        assert result.exit_code == exit_code, result.output
        assert f"ast-grep: {scan}" in result.output.splitlines()
        assert f"doctest: {doctest}" in result.output.splitlines()
        if doctest == "COMPLETED":
            reported = "1 skipped" if "+SKIP" in source else "1 passed"
            assert any(line.startswith(f"pytest: {reported}") for line in result.output.splitlines())
        if scan == "FAILED":
            assert "blocked-call" in result.output
            assert "missing_probe.py" in result.output
            assert "NOT blocked" not in result.output
