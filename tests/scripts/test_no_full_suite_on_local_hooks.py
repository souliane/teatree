"""No local git hook may run the full test suite -- push -> CI is the gate.

The full suite is CI's job (the ``pytest-overlay`` job in ci/factory.yml).
Running it on every commit blocks unrelated work when the host is loaded or a
stale-env warning trips ``filterwarnings=error`` (forcing ``SKIP=pytest`` /
``--no-verify``). CI already SKIPs the local pytest hook. These tests pin that
no commit- or push-stage hook in .pre-commit-config.yaml invokes an unscoped
pytest run -- directly or via a referenced script.
"""

import re
from pathlib import Path

import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
_CONFIG = _REPO_ROOT / ".pre-commit-config.yaml"

_BARE_PYTEST = re.compile(r"\bpytest\b(?!\s+\S*(?:\.py|::|-k\b|-m\b|tests/|src/))")
_BLOCKING_STAGES = {"commit", "pre-commit", "push", "pre-push"}


def _blocking_hooks() -> list[dict]:
    config = yaml.safe_load(_CONFIG.read_text())
    default_stages = set(config.get("default_stages", []))
    return [
        hook
        for repo in config.get("repos", [])
        for hook in repo.get("hooks", [])
        if set(hook.get("stages", default_stages)) & _BLOCKING_STAGES
    ]


class TestNoFullSuiteOnLocalHooks:
    def test_config_has_blocking_hooks(self) -> None:
        assert _blocking_hooks(), "expected commit/push-stage hooks in .pre-commit-config.yaml"

    def test_no_blocking_hook_runs_pytest_directly(self) -> None:
        offenders = [h for h in _blocking_hooks() if _BARE_PYTEST.search(h.get("entry") or "")]
        assert not offenders, (
            "commit/push hook(s) run an unscoped pytest suite -- the full suite "
            f"belongs in CI, not a local hook: {[h.get('id') for h in offenders]}"
        )

    def test_no_blocking_hook_script_runs_full_suite(self) -> None:
        offenders: list[str] = []
        for hook in _blocking_hooks():
            entry = (hook.get("entry") or "").split()
            if not entry:
                continue
            candidate = _REPO_ROOT / entry[0]
            if candidate.is_file() and _BARE_PYTEST.search(candidate.read_text()):
                offenders.append(f"{hook.get('id')} -> {entry[0]}")
        assert not offenders, (
            "commit/push hook script(s) run an unscoped pytest suite -- push -> CI "
            f"is the gate, not the local suite: {offenders}"
        )
