# test-path: cross-cutting — asserts over .pre-commit-config.yaml + pyproject.toml; no src/teatree/ mirror.
"""The pre-push stage must never run the FULL local test suite.

push -> CI is the gate. A host under load times out unrelated wall-clock and
concurrency tests (e.g. test_simultaneous_fresh_starts_never_both_claim,
test_two_worktrees_provision_serve_concurrently, test_cli_dogfood) and blocks
the push. These tests pin that no push-stage hook in .pre-commit-config.yaml
invokes an UNSCOPED pytest run -- neither directly nor via a referenced script. The
matcher lives in ``teatree.quality.full_suite_invocation`` (own tests in
``tests/teatree_quality/test_full_suite_invocation.py``), shared with the per-phase
mandate guard ``teatree.quality.local_verification`` so the two cannot drift.

The broad ``tests/quality`` directory is CI-only: even with ``push_heavy`` deselected
its ~666 subprocess-spawning tests ran ~420s locally (``-n auto``) and hit the push-hook
wall-clock cap. CI's ``test-shard`` lane runs it whole-tree on every PR, so relocating it off the
push path loses zero coverage. ``TestPushHeavyRelocatedToCI`` still pins that the
three heaviest CLASSES -- the ~63s jscpd scan (``TestScanCoverage``), the mutmut
kill-proof run (``TestMutmutKillsTheMutant``), and the >300s ast-grep whole-tree scan
(``TestBlockingSetIsGreen``) -- carry the ``push_heavy`` marker (so a scoped local run
can deselect them with ``-m "not push_heavy"``) while the cheap siblings do not.
"""

import ast
from pathlib import Path

import yaml

from teatree.quality.full_suite_invocation import declared_testpaths, runs_full_suite

_REPO_ROOT = Path(__file__).resolve().parents[1]
_CONFIG = _REPO_ROOT / ".pre-commit-config.yaml"
_BRANCH_SCOPE_WRAPPER = "scripts/hooks/branch-push-only.sh"
_PYPROJECT = _REPO_ROOT / "pyproject.toml"

# Per heavy file: the CLASS that runs the expensive subprocess (marked
# `push_heavy`, deselected at push) vs the fast/deterministic class that must
# stay SELECTED at push. Marking the whole module would lift the cheap classes
# off the push gate too, losing fast feedback on a config / manual-mutant regression.
_HEAVY_CHECKS = {
    _REPO_ROOT / "tests" / "quality" / "test_jscpd_duplication.py": {
        "heavy": ("TestScanCoverage",),
        "cheap": ("TestConfigPin",),
    },
    _REPO_ROOT / "tests" / "quality" / "test_mutation_kill_proof.py": {
        "heavy": ("TestMutmutKillsTheMutant",),
        "cheap": ("TestManualMutantKilled",),
    },
    # The >300s whole-tree ast-grep scan moves off the push gate; the fast
    # manifest-schema class stays SELECTED at push for quick config-regression feedback.
    _REPO_ROOT / "tests" / "quality" / "test_regression_rules.py": {
        "heavy": ("TestBlockingSetIsGreen",),
        "cheap": ("TestManifestSchema",),
    },
}


_TESTPATHS_ROOTS = declared_testpaths(_PYPROJECT)

#: A fixed limit: the push gate's conformance step may never exceed two minutes.

#: The route/registry totality lanes the push-time core exists for.


def _push_hooks() -> list[dict]:
    config = yaml.safe_load(_CONFIG.read_text())
    default_stages = set(config.get("default_stages", []))
    push = []
    for repo in config.get("repos", []):
        for hook in repo.get("hooks", []):
            stages = set(hook.get("stages", default_stages))
            # prek treats "push" and "pre-push" as the same stage.
            if stages & {"push", "pre-push"}:
                push.append(hook)
    return push


def _gate_argv(hook: dict) -> list[str]:
    """The gate command a push hook runs, seen through the branch-scope wrapper."""
    argv = str(hook.get("entry") or "").split()
    return argv[1:] if argv[:1] == [_BRANCH_SCOPE_WRAPPER] else argv


class TestNoFullSuiteOnPrePush:
    def test_config_has_push_hooks(self) -> None:
        # Guard the guard: if the push stage is empty the assertions below are
        # vacuous, so a renamed stage key can't silently pass this file.
        assert _push_hooks(), "expected push-stage hooks in .pre-commit-config.yaml"

    def test_no_push_hook_runs_unscoped_pytest_directly(self) -> None:
        # A SCOPED pytest (path/marker after `pytest`) is allowed; only a BARE,
        # unscoped `pytest` (the full-suite signature) is forbidden on the push path.
        offenders = [h for h in _push_hooks() if runs_full_suite(h.get("entry") or "", _TESTPATHS_ROOTS)]
        assert not offenders, (
            "pre-push hook(s) invoke an UNSCOPED pytest -- the full suite belongs in "
            f"CI, not the local push path: {[h.get('id') for h in offenders]}"
        )

    def test_widened_script_running_testpaths_root_is_rejected(self) -> None:
        # The regression: `pyproject` sets testpaths=["tests"], so `uv run pytest
        # tests/` IS the full suite. A push-gate script widened to that must be
        # REJECTED by the guard -- a trailing slash must not exempt it.
        widened = '#!/usr/bin/env bash\nset -euo pipefail\necho "=== running the suite ==="\nuv run pytest tests/\n'
        assert runs_full_suite(widened, _TESTPATHS_ROOTS), (
            "guard is blind to `pytest tests/` -- that IS the whole suite (testpaths=['tests'])"
        )

    def test_no_push_hook_script_runs_full_suite(self) -> None:
        # A push hook may shell out to a script; that script must not run the
        # unscoped suite either. Resolve `entry` to a repo file when it is one.
        offenders: list[str] = []
        for hook in _push_hooks():
            entry = _gate_argv(hook)
            if not entry:
                continue
            candidate = _REPO_ROOT / entry[0]
            if candidate.is_file():
                body = candidate.read_text()
                if runs_full_suite(body, _TESTPATHS_ROOTS):
                    offenders.append(f"{hook.get('id')} -> {entry[0]}")
        assert not offenders, (
            "pre-push hook script(s) run an unscoped pytest suite -- push -> CI "
            f"is the gate, not the local suite: {offenders}"
        )


# Wall seconds for the serial core run; a loaded 4-CPU shard takes twice what an idle one does.
# A re-run repeats a subset of the core run, so it is allowed the same wall.


def _class_decorators(source: str) -> dict[str, list[str]]:
    return {
        node.name: [ast.unparse(dec) for dec in node.decorator_list]
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ClassDef)
    }


def _has_module_push_heavy(source: str) -> bool:
    for node in ast.parse(source).body:
        targets = node.targets if isinstance(node, ast.Assign) else []
        if any(isinstance(t, ast.Name) and t.id == "pytestmark" for t in targets):
            return "push_heavy" in ast.unparse(node.value)
    return False


class TestPushHeavyRelocatedToCI:
    """The heavy CLASSES are OFF the fast local lanes; the cheap ones stay ON; CI runs all.

    The invariant is relocation, not deletion: nothing that gated before is ungated
    after -- the jscpd + mutmut + whole-tree ast-grep checks run in CI's ``test-shard``
    lane on every PR. The diff-scoped local lane is ``dev/test-affected.sh``; the ``push_heavy``
    marker keeps the three heaviest classes deselectable from any scoped local run
    (``-m "not push_heavy"``), CLASS-scoped so the cheap/deterministic siblings still run.
    This class pins every half of that contract: the marker is registered (``--strict-markers``),
    the heavy classes carry it, and the cheap classes (and the module) do NOT.
    """

    def test_push_heavy_marker_is_registered(self) -> None:
        markers = _PYPROJECT.read_text()
        # --strict-markers rejects an unregistered marker; the checks would ERROR
        # at collection if the marker were applied but not declared here.
        assert '"push_heavy:' in markers, (
            "the `push_heavy` marker must be registered in pyproject.toml "
            "[tool.pytest.ini_options] markers -- --strict-markers rejects it otherwise."
        )

    def test_heavy_classes_carry_the_marker(self) -> None:
        for path, classes in _HEAVY_CHECKS.items():
            decorators = _class_decorators(path.read_text())
            for cls in classes["heavy"]:
                assert cls in decorators, f"{path.name}::{cls} not found -- update _HEAVY_CHECKS."
                assert "pytest.mark.push_heavy" in decorators[cls], (
                    f"{path.name}::{cls} runs the expensive subprocess and must be decorated "
                    "`@pytest.mark.push_heavy` so the push hook deselects it."
                )

    def test_cheap_classes_stay_fast_lane_selected(self) -> None:
        for path, classes in _HEAVY_CHECKS.items():
            source = path.read_text()
            assert not _has_module_push_heavy(source), (
                f"{path.name} must NOT carry a module-level `push_heavy` pytestmark -- that would "
                "lift the fast config-pin / manual-mutant checks off the inner-loop lane too."
            )
            decorators = _class_decorators(source)
            for cls in classes["cheap"]:
                assert cls in decorators, f"{path.name}::{cls} not found -- update _HEAVY_CHECKS."
                assert "pytest.mark.push_heavy" not in decorators[cls], (
                    f"{path.name}::{cls} is fast + deterministic and must stay SELECTED in the fast "
                    "inner-loop lane -- it must not carry the `push_heavy` marker."
                )
