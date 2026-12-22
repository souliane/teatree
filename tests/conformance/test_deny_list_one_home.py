"""The deny list has one home; the overlay's `deny_list_line` and the session guard are the two callers that ask it."""

import ast
from pathlib import Path

import pytest

from teatree.session_guard import deny_list
from tests._factory_owned import SRC_ROOT, instance_sources

SRC = SRC_ROOT
HOME = SRC / "session_guard" / "deny_list.py"
REFUSERS = (SRC / "session_guard" / "session_guard.py",)
ASKER = SRC / "seam_default" / "config.py"
SHAPE_PRIMITIVES = frozenset(
    {
        "carries_credential",
        "has_token_shape",
        "PRODUCTION_NAME",
        "HARD_DENY_PREDICATES",
        "hard_deny_reason",
        "gate_bypass_deny_reason",
        "git_bypass_deny_reason",
        "settings_write_deny_reason",
        "mcp_write_deny_reason",
        "ruled_project_of_remote",
        "DEFAULT_BRANCHES",
        "PROTECTED_BRANCHES",
    }
)
SHAPE_ATTRIBUTES = frozenset({"removes_remote_work"})


def _names_used(tree: ast.AST) -> set[str]:
    imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.ImportFrom) for alias in node.names}
    attributes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
    return imported | attributes


def _strings(tree: ast.AST) -> set[str]:
    return {node.value for node in ast.walk(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)}


@pytest.mark.parametrize("module", REFUSERS, ids=lambda path: path.name)
def test_a_refuser_outside_the_home_uses_no_deny_list_primitive(module: Path) -> None:
    used = _names_used(ast.parse(module.read_text(encoding="utf-8")))

    assert used & (SHAPE_PRIMITIVES | SHAPE_ATTRIBUTES) == set()


@pytest.mark.parametrize("module", REFUSERS, ids=lambda path: path.name)
def test_a_refuser_outside_the_home_spells_no_deny_line_of_its_own(module: Path) -> None:
    spelled = _strings(ast.parse(module.read_text(encoding="utf-8")))

    sentences = {text for text in spelled if len(text.split()) > 2}

    assert {text for text in sentences if text.lower().startswith(("never ", "it would "))} == set()


def test_only_the_overlays_deny_list_line_and_the_session_guard_ask_the_home() -> None:
    askers = [
        path
        for path in instance_sources()
        if path != HOME
        and any(
            isinstance(node, ast.ImportFrom)
            and (
                node.module == "teatree.session_guard.deny_list" or "deny_list" in {alias.name for alias in node.names}
            )
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
    ]

    assert askers == [ASKER, SRC / "session_guard" / "session_guard.py"]


def test_the_home_names_each_of_the_admins_lines_once() -> None:
    assert len(deny_list.DENY_LIST) == len(set(deny_list.DENY_LIST)) == 5


HOOK_NAMES = frozenset({"CONFIG_GROUPS", "PROTECTED_BRANCHES", "SETTING_WRITE_TOOL"})
HOOK_HOMES = frozenset({"teatree.hooks.gate_bypass_detect", "teatree.utils.default_branches"})


def _copied_hook_values(tree: ast.Module) -> set[str]:
    copied = set()
    for node in (inner for top in tree.body if isinstance(top, ast.Assign | ast.AnnAssign) for inner in ast.walk(top)):
        if isinstance(node, ast.Set):
            words = {item.value for item in node.elts if isinstance(item, ast.Constant)}
            copied |= {"PROTECTED_BRANCHES"} if {"main", "master"} <= words else set()
            copied |= {"CONFIG_GROUPS"} if "config-setting" in words else set()
        elif isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant):
            copied |= {"SETTING_WRITE_TOOL"} if node.value.value == "config_setting_set" else set()
    return copied


@pytest.mark.parametrize("module", instance_sources(), ids=lambda path: str(path.relative_to(SRC)))
def test_no_overlay_module_keeps_its_own_copy_of_the_hooks_names(module: Path) -> None:
    assert _copied_hook_values(ast.parse(module.read_text(encoding="utf-8"))) == set()


def test_the_home_takes_the_hooks_names() -> None:
    imported = {
        alias.name
        for node in ast.walk(ast.parse(HOME.read_text(encoding="utf-8")))
        if isinstance(node, ast.ImportFrom) and node.module in HOOK_HOMES
        for alias in node.names
    }

    assert imported >= HOOK_NAMES


_FOREIGN = "https://github.com/someone/else.git"


@pytest.mark.parametrize(
    ("command", "refused"),
    [
        *((f"git push --force {_FOREIGN} {branch}", True) for branch in ("main", "master", "develop", "trunk")),
        (f"git push --force {_FOREIGN} feature-x", False),
        ("gh api -X DELETE repos/someone/else/git/refs/heads/trunk", True),
        ("gh api -X DELETE repos/someone/else/git/refs/heads/feature-x", False),
    ],
)
def test_a_force_push_or_delete_of_a_branch_the_hook_holds_is_on_the_deny_list(command: str, *, refused: bool) -> None:
    refusal = deny_list.fixed_refusal("Bash", {"command": command}, cwd="")

    assert (refusal == deny_list.BRANCH_REMOVED) is refused
