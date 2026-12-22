"""Setting-change actions and the GitLab-events subscription key are each spelled once over all of ``src/``."""

import ast
import dataclasses
from functools import cache

from teatree.config.enums import SettingChangeAction
from teatree.config.settings import UserSettings
from teatree.config.settings_loop_owned import GITLAB_EVENTS_SUBSCRIPTION
from tests.conformance._src_tree import REPO_ROOT, parsed_file, python_files

_ALL_SRC = REPO_ROOT / "src"
_ACTIONS = frozenset(action.value for action in SettingChangeAction)
_CHANGE_TABLE = ("ConfigSettingChange", "teatree_config_setting_change")


@cache
def _every_src_module() -> tuple[tuple[str, str, ast.Module], ...]:
    return tuple(
        (path.relative_to(_ALL_SRC).as_posix(), text, parsed_file(path))
        for path in python_files(_ALL_SRC)
        if "migrations" not in path.parts and (text := path.read_text(encoding="utf-8"))
    )


def _spells(tree: ast.Module, values: frozenset[str]) -> bool:
    return any(isinstance(node, ast.Constant) and node.value in values for node in ast.walk(tree))


def test_no_module_touching_the_change_history_spells_an_action() -> None:
    sites = [
        path
        for path, text, tree in _every_src_module()
        if any(name in text for name in _CHANGE_TABLE) and _spells(tree, _ACTIONS)
    ]

    assert sites == []


def test_the_subscription_key_is_spelled_once_and_names_a_setting() -> None:
    sites = [path for path, _, tree in _every_src_module() if _spells(tree, frozenset({GITLAB_EVENTS_SUBSCRIPTION}))]

    assert sites == ["teatree/config/settings_loop_owned.py"]
    assert GITLAB_EVENTS_SUBSCRIPTION in {field.name for field in dataclasses.fields(UserSettings)}


def test_a_second_spelling_is_seen() -> None:
    assert _spells(ast.parse('ConfigSettingChange.record(action="seed")'), _ACTIONS)
    assert not _spells(ast.parse("ConfigSettingChange.record(action=SettingChangeAction.SEED)"), _ACTIONS)
