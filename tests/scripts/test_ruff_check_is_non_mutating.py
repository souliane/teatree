"""``ruff check`` must inspect, not rewrite — pinned for the one project's config.

Ruff's ``fix`` setting turns a bare ``ruff check`` into a whole-tree rewrite.
That reads as a measurement command, and every agent runs it as one, so the
mutation is invisible until the diff is already there. With per-ticket worktrees
off the table this repo has exactly ONE working tree, which makes an inspecting
command that edits it the mechanism by which a concurrent agent's uncommitted
work disappears.

Fixing stays a deliberate act — ``ruff check --fix`` on the command line, and the
``args: [--fix]`` the ``ruff-check`` hook already passes in ``.pre-commit-config.yaml``.
The second half is asserted too: a "fix" that removed auto-fixing from the
hooks would satisfy the first half while breaking the gate it protects.
"""

import tomllib
from pathlib import Path

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]

#: Every config an agent's ``ruff check`` can resolve to, and why it is reachable.
_RUFF_CONFIGS = {"pyproject.toml": "the one project's config, resolved from the repo root"}

#: Ruff settings that make a bare ``ruff check`` write to disk. ``fix-only``
#: implies ``fix``, so pinning only ``fix`` leaves an equivalent default open.
_MUTATING_SETTINGS = ("fix", "fix-only")

#: The pre-commit configs whose ``ruff-check`` hook must keep fixing available.
_PRECOMMIT_CONFIGS = (".pre-commit-config.yaml",)


def _ruff_table(relative_path: str) -> dict:
    config = tomllib.loads((_REPO_ROOT / relative_path).read_text(encoding="utf-8"))
    return config["tool"]["ruff"]


def _ruff_check_hooks(relative_path: str) -> list[dict]:
    config = yaml.safe_load((_REPO_ROOT / relative_path).read_text(encoding="utf-8"))
    return [hook for repo in config["repos"] for hook in repo["hooks"] if hook["id"] == "ruff-check"]


class TestRuffCheckDoesNotRewriteTheTree:
    @pytest.mark.parametrize("relative_path", sorted(_RUFF_CONFIGS))
    @pytest.mark.parametrize("setting", _MUTATING_SETTINGS)
    def test_no_auto_fixing_default(self, relative_path: str, setting: str) -> None:
        assert _ruff_table(relative_path).get(setting, False) is False, (
            f"{relative_path} sets `{setting}` truthy under [tool.ruff], so a bare `ruff check` "
            f"REWRITES files instead of reporting on them ({_RUFF_CONFIGS[relative_path]}). "
            f"There is one working tree here, so an agent measuring lint mutates whatever else "
            f"is in flight. Fixing belongs behind an explicit `ruff check --fix`."
        )


class TestFixingStaysAvailableOnPurpose:
    """Removing auto-fix from the hooks would satisfy the gate above and break the gate itself."""

    @pytest.mark.parametrize("relative_path", _PRECOMMIT_CONFIGS)
    def test_the_ruff_check_hook_still_passes_fix(self, relative_path: str) -> None:
        hooks = _ruff_check_hooks(relative_path)

        assert hooks, f"{relative_path} no longer declares a `ruff-check` hook."
        assert all("--fix" in hook.get("args", []) for hook in hooks), (
            f"{relative_path}'s `ruff-check` hook stopped passing --fix. With the config default "
            f"now non-mutating, the hook's explicit flag is the only thing that still fixes "
            f"anything, so dropping it turns every auto-fixable violation into manual work."
        )
