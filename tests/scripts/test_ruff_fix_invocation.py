"""Ruff's auto-fix is split by INVOCATION, and each half is pinned here.

Three callers reach the same linter and want three different things:

* an agent merely INSPECTING a file runs a bare ``ruff check <path>``. It must not
  rewrite anything — the incident this pins is `ruff check` deleting deliberate
  suppressions from a file nobody asked it to change, and a named path on the
  command line overrides ``extend-exclude``, so the config default is the only
  guard. ``fix = false`` in ``[tool.ruff]`` is that guard.
* the commit hook WANTS the fix, and must not let the fixed version through
  unseen. Measured: ``ruff check --fix`` exits **0** after rewriting a file, so a
  caller that reads only the exit code learns nothing.
  ``--exit-non-zero-on-fix`` turns that into a failure the author has to re-stage.
* CI verifies and reports.

The pyproject pins ``fix = false``, so a bare check never writes.
"""

import tomllib
from pathlib import Path

import yaml

from tests._ci_workflows import REPO_ROOT

_PYPROJECTS = (REPO_ROOT / "pyproject.toml", REPO_ROOT / "pyproject.toml")
_PREK_CONFIGS = (REPO_ROOT / ".pre-commit-config.yaml",)


def _ruff_check_args(config: Path) -> list[str]:
    parsed = yaml.safe_load(config.read_text(encoding="utf-8"))
    return [
        arg
        for repo in parsed["repos"]
        for hook in repo["hooks"]
        if hook["id"] == "ruff-check"
        for arg in hook.get("args", [])
    ]


class TestABareRuffCheckNeverRewrites:
    def test_every_pyproject_pins_fix_false(self) -> None:
        for pyproject in _PYPROJECTS:
            ruff = tomllib.loads(pyproject.read_text(encoding="utf-8"))["tool"]["ruff"]
            assert ruff.get("fix") is False, f"{pyproject} lost `fix = false` — a bare `ruff check` now rewrites"


class TestTheHookFixesAndThenFails:
    def test_every_ruff_check_hook_asks_for_the_fix(self) -> None:
        for config in _PREK_CONFIGS:
            assert "--fix" in _ruff_check_args(config), f"{config} stopped auto-fixing at commit time"

    def test_every_ruff_check_hook_fails_the_run_it_fixed(self) -> None:
        for config in _PREK_CONFIGS:
            assert "--exit-non-zero-on-fix" in _ruff_check_args(config), (
                f"{config} would let a hook-rewritten file through on exit 0"
            )
