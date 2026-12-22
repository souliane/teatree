"""Whether a command keeps secret scanning from running, and how a shell's script is found, each have one home.

Both screens (the coordinator's limit rules and the session guard's deny list) ask :mod:`teatree.hooks.scanning_off`;
neither spells a scanning file, an uninstall, the skip-hooks flag, a shell list or find's runners of its own.
"""

import ast
from pathlib import Path

import pytest

from teatree.hooks.scanning_off import SCANNING_CONFIG
from tests._factory_owned import SRC_ROOT
from tests.conformance._src_tree import python_files

HOME = SRC_ROOT / "hooks" / "scanning_off.py"
SHELL_HOME = SRC_ROOT / "agents" / "shell_wrapper.py"
SCREENS = (SRC_ROOT / "agents" / "coordinator_limit_rules.py", SRC_ROOT / "session_guard" / "deny_list.py")
SCREEN_PACKAGES = sorted([*python_files(SRC_ROOT / "agents"), *python_files(SRC_ROOT / "session_guard")])
FLAG = "--no-" + "verify"


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _strings(path: Path) -> set[str]:
    return {
        node.value for node in ast.walk(_tree(path)) if isinstance(node, ast.Constant) and isinstance(node.value, str)
    }


def _set_literals(path: Path) -> list[set[str]]:
    return [
        {element.value for element in node.elts if isinstance(element, ast.Constant) and isinstance(element.value, str)}
        for node in ast.walk(_tree(path))
        if isinstance(node, ast.Set)
    ]


@pytest.mark.parametrize("screen", SCREENS, ids=lambda path: path.parent.name)
def test_each_screen_asks_the_home_whether_a_command_keeps_scanning_off(screen: Path) -> None:
    asked = {
        alias.name
        for node in ast.walk(_tree(screen))
        if isinstance(node, ast.ImportFrom) and node.module == "teatree.hooks.scanning_off"
        for alias in node.names
    }

    assert "switches_scanning_off" in asked


@pytest.mark.parametrize("module", SCREEN_PACKAGES, ids=lambda path: path.relative_to(SRC_ROOT).as_posix())
def test_no_screen_module_spells_a_scanning_file_an_uninstall_or_the_skip_hooks_flag(module: Path) -> None:
    spelled = _strings(module)

    assert spelled & (SCANNING_CONFIG | {"uninstall", FLAG}) == set()
    assert not any("pre-commit-config" in text or ".git" + "leaks" in text for text in spelled)


def test_only_the_shell_home_lists_the_shells_the_wrappers_and_finds_runners() -> None:
    listing = {
        module
        for module in SCREEN_PACKAGES
        if any(
            {"bash", "sh"} <= found or {"sudo", "nohup"} <= found or "-execdir" in found
            for found in _set_literals(module)
        )
    }

    assert listing == {SHELL_HOME}
