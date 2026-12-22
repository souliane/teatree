# test-path: cross-cutting
"""Anti-vacuity RED scenarios R1-R7 — the safety-bias proof for the push gate.

Each scenario is a diff that SHOULD trip a check but sits OUTSIDE a naive
affected-set; each must still force a whole-tree FULL run. The proof is the
DIVERGENCE from a naive selector (``_naive_astgrep_scope`` / ``_naive_doctest_scope``
— a scoper WITHOUT the FULL-trigger table): the naive selector would report a
scoped/empty green (the false green), while the real ``plan_push_gate`` forces
FULL. A test that passed on the naive selector would guard nothing, so the
divergence is the anti-vacuity receipt (``/t3:code`` § TDD).

R4 is the soundness PIN (not a divergence): it proves scoping doctests IS sound —
an unchanged module's stale docstring is main's/CI's concern, so the changed
module is the only doctest target and no import graph is needed.
"""

import os
import shlex
import signal
import sys
from collections.abc import Sequence
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from teatree.quality import push_gate as push_gate_mod
from teatree.quality.changed_set import ChangedSet, ChangedSetError, ChangeEntry
from teatree.quality.push_gate import (
    WHOLE_TREE_DOCTEST,
    DoctestOutcome,
    PushGatePlan,
    _run_doctests,
    plan_push_gate,
    resolve_plan,
    run_push_gate,
    sweep_command,
)
from teatree.quality.pytest_resource_contract import OUTER_RUN_STATE
from teatree.quality.regression_scan import AstGrepUnavailableError
from teatree.utils.django_db.runner import runner_prefix


def _changed(*entries: tuple[str, str]) -> ChangedSet:
    return ChangedSet(entries=tuple(ChangeEntry(status=s, path=p) for s, p in entries), base_ref="origin/main")


def _swept(returncode: int, output: str = "") -> SimpleNamespace:
    return SimpleNamespace(returncode=returncode, stdout=output, stderr="")


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _sweep_passed(_targets: Sequence[Path], _repo: Path) -> DoctestOutcome:
    return DoctestOutcome(ok=True, returncode=0, output="")


def _sweep_failed(_targets: Sequence[Path], _repo: Path) -> DoctestOutcome:
    return DoctestOutcome(ok=False, returncode=1, output="1 failed")


def _naive_astgrep_scope(changed: ChangedSet) -> list[str]:
    """A naive selector WITHOUT the FULL-trigger table — the stub the bias must beat.

    Scopes ast-grep to the changed ``.py`` files under src/tests only, ignoring
    status and every rule/config/data trigger. Whatever it does NOT list is
    silently un-scanned — the false-green this gate exists to forbid.
    """
    return [
        e.path
        for e in changed.entries
        if e.path.endswith(".py") and (e.path.startswith("src/teatree/") or e.path.startswith("tests/"))
    ]


def _naive_doctest_scope(changed: ChangedSet) -> list[str]:
    return [e.path for e in changed.entries if e.path.endswith(".py") and e.path.startswith("src/teatree/")]


class TestR1AstGrepRuleFlagsUntouchedFile:
    def test_astgrep_rule_edit_forces_full(self) -> None:
        offender = "src/teatree/core/overlay.py"  # an UNCHANGED file the edited rule now flags
        changed = _changed(("M", ".ast-grep/blocking/except-swallow-to-empty.yml"))
        assert offender not in _naive_astgrep_scope(changed), "naive scope MISSES the untouched offender"
        plan = plan_push_gate(changed)
        assert plan.is_full
        assert ".ast-grep" in plan.reason
        assert plan.astgrep_scope is None, "FULL scans the whole tree, catching the planted offender"


class TestR2NewRuleNewlyViolatesCleanFile:
    def test_manifest_and_rule_add_forces_full(self) -> None:
        changed = _changed(
            ("M", "src/teatree/quality/regression_rules.yaml"),
            ("A", ".ast-grep/blocking/new-rule.yml"),
        )
        assert _naive_astgrep_scope(changed) == [], "naive scope is empty — a previously-clean file is never re-scanned"
        assert plan_push_gate(changed).is_full


class TestR3ConftestChangesDoctestSemantics:
    def test_conftest_forces_full_doctest(self) -> None:
        changed = _changed(("M", "tests/conftest.py"))
        # Naive DOCTEST scope is empty (no src .py changed) — a tree-wide doctest
        # option/fixture change would be silently skipped.
        assert _naive_doctest_scope(changed) == []
        plan = plan_push_gate(changed)
        assert plan.is_full
        assert plan.doctest_targets == (WHOLE_TREE_DOCTEST,)

    def test_pyproject_forces_full(self) -> None:
        plan = plan_push_gate(_changed(("M", "pyproject.toml")))
        assert plan.is_full


class TestR4DoctestLocalityIsSound:
    """The soundness pin: doctest scoping needs no import graph — failures are local."""

    def test_changed_base_module_scopes_doctest_to_itself_only(self) -> None:
        base = "src/teatree/foundation.py"
        consumer = "src/teatree/consumer.py"  # UNCHANGED — its docstring may use base's API
        plan = plan_push_gate(_changed(("M", base)))
        assert not plan.is_full
        assert plan.doctest_targets == (Path(base),)
        # The unchanged consumer's docstring is main's / CI's concern, never the
        # push gate's — that locality is WHY doctest scoping is safe without a graph.
        assert Path(consumer) not in plan.doctest_targets


class TestR5DeleteOrRename:
    def test_delete_forces_full(self) -> None:
        changed = _changed(("D", "src/teatree/foo.py"))
        # A naive selector ignoring status would treat the deleted path as a normal
        # scoped src file; the real classifier forces FULL (its edges are gone).
        assert not plan_push_gate_naive_is_full(changed)
        assert plan_push_gate(changed).is_full

    def test_rename_forces_full(self) -> None:
        assert plan_push_gate(_changed(("R", "src/teatree/renamed.py"))).is_full


class TestR6NonPythonDataFile:
    def test_yaml_corpus_under_src_forces_full(self) -> None:
        changed = _changed(("M", "src/teatree/eval/corpus/scenario.yaml"))
        assert _naive_astgrep_scope(changed) == [], "naive scope misses a data-driven yaml a test reads at runtime"
        assert plan_push_gate(changed).is_full

    def test_fixture_under_tests_forces_full(self) -> None:
        assert plan_push_gate(_changed(("M", "tests/fixtures/data.json"))).is_full


class TestR7Unclassifiable:
    def test_unknown_path_forces_full(self) -> None:
        changed = _changed(("M", "some/weird/artifact.xyz"))
        assert _naive_astgrep_scope(changed) == []
        plan = plan_push_gate(changed)
        assert plan.is_full
        assert "fail-safe" in plan.reason or "unclassifiable" in plan.reason

    def test_astgrep_engine_absent_defers_loudly_never_wedges(self) -> None:
        # R7 engine-absent: the ast-grep portion is DEFERRED to the CI backstop with
        # a LOUD notice — never silently green, never a wedged push (CI is the guarantor).
        plan = plan_push_gate(_changed(("M", "src/teatree/core/session.py")))

        def _raise(*_args: object, **_kwargs: object) -> list[dict]:
            message = "no engine on PATH"
            raise AstGrepUnavailableError(message)

        result = run_push_gate(
            plan,
            repo_root=Path.cwd(),
            doctest_runner=_sweep_passed,
            astgrep_scanner=_raise,
        )
        assert result.astgrep_deferred is True
        assert result.status == "DEFERRED"
        assert result.ok is True, "a missing ast-grep engine must not wedge the push"
        assert any("ast-grep" in note.lower() for note in result.notes)


class TestFlagGatingAndExecutor:
    def test_flag_on_scopes_a_clean_src_diff(self) -> None:
        plan = plan_push_gate(_changed(("M", "src/teatree/core/session.py")))
        assert not plan.is_full
        assert plan.doctest_targets == (Path("src/teatree/core/session.py"),)
        assert plan.astgrep_scope == (Path("src/teatree/core/session.py"),)

    def test_executor_fails_on_ast_grep_finding(self) -> None:
        plan = plan_push_gate(_changed(("M", "src/teatree/core/session.py")))
        finding = {"check_id": "except-swallow-to-empty", "path": "src/teatree/core/session.py", "start": {"line": 3}}
        result = run_push_gate(
            plan,
            repo_root=Path.cwd(),
            doctest_runner=_sweep_passed,
            astgrep_scanner=lambda *_a, **_k: [finding],
        )
        assert result.ok is False
        assert result.status == "FAILED"
        assert result.astgrep_findings == (finding,)

    def test_executor_fails_on_doctest_failure(self) -> None:
        plan = plan_push_gate(_changed(("M", "src/teatree/core/session.py")))
        result = run_push_gate(
            plan,
            repo_root=Path.cwd(),
            doctest_runner=_sweep_failed,
            astgrep_scanner=lambda *_a, **_k: [],
        )
        assert result.ok is False


def plan_push_gate_naive_is_full(changed: ChangedSet) -> bool:
    """Naive: FULL only when nothing scopable — a deleted src .py still 'scopes'.

    Models the status-blind selector R5 must beat: it never forces FULL on a
    delete/rename because it treats the (gone) path as a scoped src file.
    """
    return not _naive_astgrep_scope(changed) and not _naive_doctest_scope(changed)


class TestResolvePlanAndDoctestRunner:
    def test_resolve_plan_dirty_merge_base_forces_full(self) -> None:
        with patch.object(push_gate_mod, "changed_paths", side_effect=ChangedSetError("dirty")):
            plan = resolve_plan("origin/main")
        assert plan.is_full
        assert "could not compute" in plan.reason

    def test_resolve_plan_scopes_a_clean_diff(self) -> None:
        changed = _changed(("M", "src/teatree/core/session.py"))
        with patch.object(push_gate_mod, "changed_paths", return_value=changed):
            plan = resolve_plan("origin/main")
        assert not plan.is_full
        assert plan.doctest_targets == (Path("src/teatree/core/session.py"),)

    def test_run_doctests_empty_targets_is_true_without_running(self) -> None:
        with patch.object(push_gate_mod, "run_allowed_to_fail") as run:
            assert _run_doctests((), Path.cwd()).ok is True
        run.assert_not_called()

    def test_run_doctests_invokes_pytest_doctest_modules(self) -> None:
        with patch.object(push_gate_mod, "run_allowed_to_fail", return_value=_swept(0)) as run:
            outcome = _run_doctests((Path("src/teatree/x.py"),), Path.cwd())
        assert outcome.ok is True
        cmd = run.call_args.args[0]
        assert "--doctest-modules" in cmd
        assert "src/teatree/x.py" in cmd

    def test_run_doctests_uses_project_interpreter_not_sys_executable(self) -> None:
        # Under `uv tool install`, sys.executable is the tool venv (no pytest),
        # so the gate exit-1'd on every diff. It must invoke repo_root's own pytest via
        # the runner-prefix chokepoint, never sys.executable and never a
        # hand-rolled prefix.
        with patch.object(push_gate_mod, "run_allowed_to_fail", return_value=_swept(0)) as run:
            _run_doctests((Path("src/teatree/x.py"),), Path.cwd())
        cmd = run.call_args.args[0]
        expected_prefix = [*runner_prefix(Path.cwd()), "-m", "pytest"]
        assert cmd[: len(expected_prefix)] == expected_prefix
        assert sys.executable not in cmd

    def test_run_doctests_reports_failure_on_real_doctest_failure(self) -> None:
        with patch.object(push_gate_mod, "run_allowed_to_fail", return_value=_swept(1)):
            assert _run_doctests((Path("src/teatree/x.py"),), Path.cwd()).ok is False

    def test_run_doctests_no_doctests_collected_is_ok(self) -> None:
        # pytest exit 5 = "no tests collected": a module with no `>>>` example is
        # not a doctest failure (teatree is near-zero-comments), so the gate passes.
        with patch.object(push_gate_mod, "run_allowed_to_fail", return_value=_swept(5)):
            assert _run_doctests((Path("src/teatree/x.py"),), Path.cwd()).ok is True

    @pytest.mark.integration
    def test_killed_doctest_process_survives_as_a_signal_exit_in_the_gate_result(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        probe = tmp_path / "killed_doctest.py"
        probe.write_text(
            '"""\n>>> import os, signal\n>>> os.kill(os.getpid(), signal.SIGKILL)\n"""\n',
            encoding="utf-8",
        )
        repo_root = _repo_root()
        ini = shlex.quote(str(repo_root / "pyproject.toml"))
        monkeypatch.setenv("PYTEST_ADDOPTS", f"-c {ini} -p no:randomly -n0")
        plan = PushGatePlan(
            is_full=False,
            reason="signal propagation probe",
            doctest_targets=(probe,),
            astgrep_scope=(),
        )

        result = run_push_gate(plan, repo_root=repo_root, astgrep_scanner=lambda *_a, **_k: [])

        assert result.exit_code == 128 + signal.SIGKILL


class TestDoctestSweepIsDiagnosableAndUnpoisoned:
    """The sweep must resolve pytest's own settings, and say why it failed.

    Two defects with one blast radius. The gate reads its feature flag through the
    sanctioned ``django.setup()`` entry point, whose ``setdefault`` leaves
    ``DJANGO_SETTINGS_MODULE`` in this process's environment; handing that
    environment to the child makes pytest-django rank it ABOVE the ini, so the sweep
    collects the tree under application settings CI never uses. And ``_run_doctests``
    reduced the run to a bool, so the resulting failure reached the operator as a
    bare exit 1 — indistinguishable from an environmental flake, and unactionable.
    """

    def test_sweep_child_never_inherits_this_process_settings_module(self) -> None:
        with (
            patch.dict(os.environ, {"DJANGO_SETTINGS_MODULE": "teatree.settings"}),
            patch.object(push_gate_mod, "run_allowed_to_fail", return_value=_swept(0)) as run,
        ):
            _run_doctests((Path("src/teatree/x.py"),), Path.cwd())
        env = run.call_args.kwargs["env"]
        assert "DJANGO_SETTINGS_MODULE" not in env, (
            "the sweep must let pytest's ini choose the settings module, not this process"
        )

    def test_emitted_reproduction_is_the_command_the_gate_actually_runs(self) -> None:
        targets = (Path("src/teatree/x.py"),)
        with (
            patch.dict(os.environ, dict.fromkeys(OUTER_RUN_STATE, "outer")),
            patch.object(push_gate_mod, "run_allowed_to_fail", return_value=_swept(0)) as run,
        ):
            _run_doctests(targets, Path.cwd())
            lacking = {name for name in os.environ if name not in run.call_args.kwargs["env"]}
            emitted = sweep_command(Path.cwd(), targets)
        unset = [part.removeprefix("-u") for part in emitted[1:] if part.startswith("-u")]
        assert emitted[0] == "env"
        assert set(unset) == lacking, "a hand-run reproduction must leave out exactly what the sweep's child lacks"
        assert emitted[1 + len(unset) :] == run.call_args.args[0], (
            "the emitted command must not drift from the executed argv"
        )

    def test_sweep_child_keeps_the_parents_worker_lease_and_cap(self) -> None:
        held = {"FACTORY_PYTEST_WORKER_LEASE": "/pool/pytest-worker-slots:1", "PYTEST_XDIST_AUTO_NUM_WORKERS": "3"}
        with (
            patch.dict(os.environ, held),
            patch.object(push_gate_mod, "run_allowed_to_fail", return_value=_swept(0)) as run,
        ):
            _run_doctests((Path("src/teatree/x.py"),), Path.cwd())
        env = run.call_args.kwargs["env"]
        assert {name: env.get(name) for name in held} == held

    def test_sweep_child_keeps_the_rest_of_the_environment(self) -> None:
        with (
            patch.dict(os.environ, {"DJANGO_SETTINGS_MODULE": "teatree.settings", "PATH": "/probe/bin"}),
            patch.object(push_gate_mod, "run_allowed_to_fail", return_value=_swept(0)) as run,
        ):
            _run_doctests((Path("src/teatree/x.py"),), Path.cwd())
        assert run.call_args.kwargs["env"]["PATH"] == "/probe/bin"

    def test_failing_sweep_note_carries_exit_code_targets_and_output(self) -> None:
        plan = plan_push_gate(_changed(("M", "dev/test-shuffle.sh")))
        assert plan.is_full, "a FULL escalation is the shape that dies silently"
        sweep = DoctestOutcome(ok=False, returncode=2, output="ERROR collecting src/teatree/probe.py\nBoomError")
        result = run_push_gate(
            plan,
            repo_root=Path.cwd(),
            doctest_runner=lambda _t, _r: sweep,
            astgrep_scanner=lambda *_a, **_k: [],
        )
        assert result.ok is False
        joined = "\n".join(result.notes)
        assert "BoomError" in joined, "the gate must echo the sweep's own output, not just exit non-zero"
        assert "src/teatree/probe.py" in joined
        assert "exited 2" in joined
        assert str(WHOLE_TREE_DOCTEST) in joined

    def test_passing_sweep_adds_no_note(self) -> None:
        plan = plan_push_gate(_changed(("M", "src/teatree/core/session.py")))
        result = run_push_gate(
            plan,
            repo_root=Path.cwd(),
            doctest_runner=lambda _t, _r: DoctestOutcome(ok=True, returncode=0, output="1 passed"),
            astgrep_scanner=lambda *_a, **_k: [],
        )
        assert result.ok is True
        assert not any("1 passed" in note for note in result.notes)

    def test_silent_sweep_still_says_something_actionable(self) -> None:
        plan = plan_push_gate(_changed(("M", "src/teatree/core/session.py")))
        result = run_push_gate(
            plan,
            repo_root=Path.cwd(),
            doctest_runner=lambda _t, _r: DoctestOutcome(ok=False, returncode=137, output=""),
            astgrep_scanner=lambda *_a, **_k: [],
        )
        assert result.ok is False
        assert any("137" in note for note in result.notes)

    @pytest.mark.integration
    def test_real_sweep_resolves_the_ini_settings_despite_a_poisoned_parent(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """Spawn the real sweep with the poisoned variable set and read back what the child saw.

        The probe module's doctest asserts the value pytest-django resolved, so a
        child that inherited the parent's value fails the sweep outright.
        """
        probe = tmp_path / "settings_probe.py"
        probe.write_text(
            'def resolved() -> str:\n    """\n    >>> import os\n'
            '    >>> os.environ["DJANGO_SETTINGS_MODULE"]\n'
            "    'tests.django_settings'\n"
            '    """\n    return ""\n'
        )
        repo_root = _repo_root()
        monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "teatree.settings")
        # `-c` pins the repo's own ini for a probe that lives outside the tree; a real
        # sweep targets `src/` and finds it by rootdir. `-n0` keeps one probe cheap.
        ini = shlex.quote(str(repo_root / "pyproject.toml"))
        monkeypatch.setenv("PYTEST_ADDOPTS", f"-c {ini} -p no:randomly -n0")

        outcome = _run_doctests((probe,), repo_root)

        assert outcome.ok is True, outcome.output


class TestReportShape:
    def test_full_and_scoped_reports_are_human_readable(self) -> None:
        full = plan_push_gate(_changed(("M", "pyproject.toml")))
        assert full.report().startswith("push-gate: FULL")
        scoped = plan_push_gate(_changed(("M", "src/teatree/core/session.py")))
        assert scoped.report().startswith("push-gate: SCOPED")


@pytest.mark.parametrize(
    "plan",
    [
        PushGatePlan(is_full=True, reason="r", doctest_targets=(WHOLE_TREE_DOCTEST,), astgrep_scope=None),
        PushGatePlan(
            is_full=False,
            reason="r",
            doctest_targets=(Path("src/teatree/x.py"),),
            astgrep_scope=(Path("src/teatree/x.py"),),
        ),
    ],
)
def test_plan_is_frozen(plan: PushGatePlan) -> None:
    with pytest.raises(AttributeError):
        plan.is_full = not plan.is_full  # ty: ignore[invalid-assignment] — the assignment IS the assertion: asserted to raise.


@pytest.mark.parametrize(
    "blocking_files",
    [None, {}, {"notes.yml": "description: declares no rule id\n"}],
    ids=["absent", "empty", "no-rule-id"],
)
def test_zero_declared_rules_is_a_failure_not_an_engine_deferral(
    tmp_path: Path, blocking_files: dict[str, str] | None
) -> None:
    plan = plan_push_gate(_changed(("M", "src/teatree/core/session.py")))
    if blocking_files is not None:
        blocking_dir = tmp_path / ".ast-grep" / "blocking"
        blocking_dir.mkdir(parents=True)
        for name, text in blocking_files.items():
            (blocking_dir / name).write_text(text, encoding="utf-8")

    result = run_push_gate(plan, repo_root=tmp_path, doctest_runner=_sweep_passed)

    assert result.ok is False
    assert result.astgrep_deferred is False
    assert result.status == "NO_RULES"
    assert result.exit_code != 0
    assert any("no blocking rules" in note.lower() for note in result.notes)


def test_clean_and_deferred_scans_have_distinct_statuses(tmp_path: Path) -> None:
    plan = plan_push_gate(_changed(("M", "src/teatree/core/session.py")))
    (tmp_path / ".ast-grep" / "blocking").mkdir(parents=True)
    (tmp_path / ".ast-grep" / "blocking" / "rule.yml").write_text("id: rule\n", encoding="utf-8")

    clean = run_push_gate(plan, repo_root=tmp_path, doctest_runner=_sweep_passed, astgrep_scanner=lambda *_a, **_k: [])

    assert clean.ok is True
    assert clean.status == "CLEAN"
