"""A commit in an agent pod type-checks its staged files, not the tree: the tree alone costs about 1.2 GiB."""

from pathlib import Path

import yaml

CONFIG = Path(__file__).resolve().parents[2] / ".pre-commit-config.yaml"
TYPE_CHECKERS = ("ty check", "mypy", "pyright")
SOURCE_ROOTS = ("src", "scripts", "hooks", "tests", ".")
COMMIT_STAGES = {"pre-commit", "pre-merge-commit"}


def _hooks(config: Path = CONFIG) -> list[dict]:
    loaded = yaml.safe_load(config.read_text(encoding="utf-8"))
    default_stages = loaded.get("default_stages", [])
    return [{"stages": default_stages, **hook} for repo in loaded["repos"] for hook in repo["hooks"]]


def _checks_the_tree_at_commit(hook: dict) -> bool:
    entry = str(hook.get("entry", ""))
    if not any(checker in entry for checker in TYPE_CHECKERS) or not COMMIT_STAGES & set(hook["stages"]):
        return False
    names_a_root = any(word in SOURCE_ROOTS for word in entry.split())
    return names_a_root or hook.get("always_run", False) or hook.get("pass_filenames", True) is False


def test_no_type_check_hook_loads_the_whole_tree_at_commit() -> None:
    assert [hook["id"] for hook in _hooks() if _checks_the_tree_at_commit(hook)] == []


def test_the_name_check_still_runs_at_commit_on_the_files_of_the_four_trees() -> None:
    [hook] = [hook for hook in _hooks() if hook["id"] == "no-unresolvable-names"]

    assert set(hook["stages"]) >= COMMIT_STAGES
    assert hook["pass_filenames"] is True
    assert hook["require_serial"] is True
    assert hook["files"] == r"^(src|scripts|hooks)/.*\.py$"


def test_control_a_hook_that_names_the_trees_is_caught() -> None:
    whole_tree = {"id": "planted", "entry": "uv run ty check src tests", "stages": ["pre-commit"]}
    always = {"id": "planted", "entry": "uv run ty check", "always_run": True, "stages": ["pre-commit"]}
    at_push = {"id": "planted", "entry": "uv run ty check src", "stages": ["pre-push"]}

    assert _checks_the_tree_at_commit(whole_tree)
    assert _checks_the_tree_at_commit(always)
    assert not _checks_the_tree_at_commit(at_push)
