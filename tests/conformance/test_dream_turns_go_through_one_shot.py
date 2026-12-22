"""Both dream model calls run as tool-free one-shot turns, and no dream module builds agent options of its own."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files

DREAM = SRC_DIR / "loops" / "dream"
SDK = "claude_agent_sdk"
OPTIONS_CLASS = "ClaudeAgentOptions"
ONE_SHOT_CALLS = frozenset({"run_one_shot", "run_one_shot_strict"})
DREAM_MODEL_CALLS = ("sdk_distiller.py", "sdk_eval_synthesizer.py")


def _called_name(call: ast.Call) -> str:
    return getattr(call.func, "id", getattr(call.func, "attr", ""))


def _is_own_sdk_use(node: ast.AST) -> bool:
    if isinstance(node, ast.ImportFrom):
        return (node.module or "").split(".")[0] == SDK
    if isinstance(node, ast.Import):
        return any(alias.name.split(".")[0] == SDK for alias in node.names)
    return isinstance(node, ast.Call) and _called_name(node) == OPTIONS_CLASS


def _own_sdk_use(tree: ast.Module) -> list[int]:
    return sorted(node.lineno for node in ast.walk(tree) if _is_own_sdk_use(node))


def _one_shot_calls(tree: ast.Module) -> int:
    return sum(1 for node in ast.walk(tree) if isinstance(node, ast.Call) and _called_name(node) in ONE_SHOT_CALLS)


def _modules_with_own_sdk_use(root: Path) -> list[str]:
    return [
        f"{path.relative_to(root)}:{line}" for path in python_files(root) for line in _own_sdk_use(parsed_file(path))
    ]


def test_no_dream_module_builds_agent_options_of_its_own() -> None:
    assert python_files(DREAM), "the scan found no dream module"
    assert _modules_with_own_sdk_use(DREAM) == []


def test_each_dream_model_call_is_a_one_shot_turn() -> None:
    assert {name: _one_shot_calls(parsed_file(DREAM / name)) for name in DREAM_MODEL_CALLS} == dict.fromkeys(
        DREAM_MODEL_CALLS, 1
    )


def test_the_scan_sees_a_dream_module_that_builds_its_own_turn(tmp_path: Path) -> None:
    (tmp_path / "distiller.py").write_text(
        "from claude_agent_sdk import ClaudeAgentOptions, query\n"
        "import claude_agent_sdk.types\n"
        "options = ClaudeAgentOptions(tools=[])\n",
        encoding="utf-8",
    )
    (tmp_path / "synthesizer.py").write_text(
        "from teatree.agents.one_shot import run_one_shot_strict\nrun_one_shot_strict('p', spec)\n", encoding="utf-8"
    )

    assert _modules_with_own_sdk_use(tmp_path) == ["distiller.py:1", "distiller.py:2", "distiller.py:3"]
    assert _one_shot_calls(parsed_file(tmp_path / "synthesizer.py")) == 1
    assert _one_shot_calls(parsed_file(tmp_path / "distiller.py")) == 0
