"""Lane B builds no toolset a coordinating run can call without the coordinator's one screen."""

import ast
from pathlib import Path

from teatree.agents.coordinator_classify import LANE_B_ARGUMENTS
from teatree.agents.lane_b import coordinator_screen, filesystem, shell, tool_names, toolsets

_SCREEN = "screened"
_BUILDERS = frozenset({"build_mcp_toolsets", "HardDenyToolset", "build_mailbox_toolset"})


def _called(node: ast.AST) -> str:
    func = node.func if isinstance(node, ast.Call) else None
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


def test_every_toolset_lane_b_builds_goes_through_the_coordinator_screen() -> None:
    tree = ast.parse(Path(toolsets.__file__).read_text(encoding="utf-8"))
    screened_calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and _called(node) == _SCREEN]
    inside = {id(inner) for call in screened_calls for inner in ast.walk(call)}
    builds = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and _called(node) in _BUILDERS]

    assert builds, "the module builds no toolset, so this pin reads nothing"
    assert [ast.unparse(node) for node in builds if id(node) not in inside] == []


def _registered_tools(module_path: str) -> list[tuple[str, set[str]]]:
    """(tool name, argument names) of every function a Lane B module registers as a tool."""
    tree = ast.parse(Path(module_path).read_text(encoding="utf-8"))
    params = {
        node.name: {arg.arg for arg in node.args.args if arg.arg != "ctx"}
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef)
    }
    registered = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _called(node) == "add_function" and isinstance(node.args[0], ast.Name):
            name = next(kw.value for kw in node.keywords if kw.arg == "name")
            tool = getattr(tool_names, name.id) if isinstance(name, ast.Name) else ast.literal_eval(name)
            registered.append((tool, params[node.args[0].id]))
    return registered


def test_every_argument_of_every_lane_b_file_or_shell_tool_has_a_classifier_name() -> None:
    registered = [tool for module in (filesystem, shell) for tool in _registered_tools(module.__file__)]

    assert registered, "no Lane B tool was found, so this pin reads nothing"
    assert [
        (tool, names - set(LANE_B_ARGUMENTS.get(tool, {})))
        for tool, names in registered
        if names - set(LANE_B_ARGUMENTS.get(tool, {}))
    ] == []


def test_lane_b_screens_the_arguments_its_tool_acts_on_never_the_raw_ones() -> None:
    tree = ast.parse(Path(coordinator_screen.__file__).read_text(encoding="utf-8"))
    screen_calls = [node for node in ast.walk(tree) if isinstance(node, ast.Call) and _called(node) == "screen"]

    assert screen_calls, "no screen call was found, so this pin reads nothing"
    assert [ast.unparse(call) for call in screen_calls if _called(call.args[1]) != "screened_arguments"] == []
