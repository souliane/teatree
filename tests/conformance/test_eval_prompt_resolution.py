"""Eval consumers must look up a scenario's prompt through the prompt loader's search path."""

import ast

from tests.conformance._src_tree import REPO_ROOT, parsed_file


def test_eval_consumers_do_not_resolve_raw_agent_paths() -> None:
    root = REPO_ROOT / "src/teatree/eval"
    offenders = {
        file.name
        for file in root.glob("*.py")
        if "agent_path" in file.read_text() and file.name != "agent_prompt.py"
        for call in ast.walk(parsed_file(file))
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name) and call.func.id == "Path"
        if any(isinstance(arg, ast.Attribute) and arg.attr == "agent_path" for arg in call.args)
    }
    assert not offenders, sorted(offenders)
