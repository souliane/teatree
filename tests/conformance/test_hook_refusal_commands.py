"""Hook launches must not target commands that always refuse their work."""

import ast
from pathlib import Path

import pytest
from django.core.management import get_commands
from typer.main import get_command

from hooks.scripts.t3_invocation import overlay_cli_group
from teatree.cli import app
from tests.conformance._src_tree import python_files

_HOOK_SCRIPTS = Path(__file__).resolve().parents[2] / "hooks" / "scripts"
_REFUSAL_ONLY = {"speak"}


def _dynamic_overlay_group(tree: ast.Module, call: ast.Call, monkeypatch: pytest.MonkeyPatch) -> str:
    argument = call.args[0]
    assert isinstance(argument, ast.Name), ast.unparse(call)
    scopes = [node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and call in ast.walk(node)]
    assert any(
        isinstance(node, ast.Assign)
        and any(isinstance(target, ast.Name) and target.id == argument.id for target in node.targets)
        and isinstance(node.value, ast.Call)
        and isinstance(node.value.func, ast.Name)
        and node.value.func.id == "overlay_cli_group"
        and node.lineno < call.lineno
        for scope in scopes
        for node in ast.walk(scope)
    ), ast.unparse(call)
    monkeypatch.setenv("T3_OVERLAY_NAME", "t3-teatree")
    group = overlay_cli_group()
    assert group == "teatree"
    return group


def _launch_prefix(tree: ast.Module, node: ast.AST, monkeypatch: pytest.MonkeyPatch) -> str | None:
    if not isinstance(node, ast.Call) or not isinstance(node.func, (ast.Name, ast.Attribute)):
        return None
    name = node.func.id if isinstance(node.func, ast.Name) else node.func.attr
    if name == "t3_argv" and node.args:
        if isinstance(node.args[0], ast.Constant) and isinstance(node.args[0].value, str):
            return node.args[0].value
        return _dynamic_overlay_group(tree, node, monkeypatch)
    if name == "spawn_t3_detached" and node.args and isinstance(node.args[0], ast.List):
        argv = node.args[0].elts
        if len(argv) > 1 and isinstance(argv[1], ast.Constant) and isinstance(argv[1].value, str):
            return argv[1].value
    return None


def test_hook_launches_do_not_target_refusal_only_commands(monkeypatch: pytest.MonkeyPatch) -> None:
    launches: set[str] = set()
    for path in python_files(_HOOK_SCRIPTS):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if prefix := _launch_prefix(tree, node, monkeypatch):
                launches.add(prefix)
    assert {"tool", "teatree"} <= launches
    assert not launches & _REFUSAL_ONLY


def test_refusal_only_speak_entry_points_are_absent() -> None:
    assert "speak" not in get_command(app).commands
    assert "speak" not in get_commands()
