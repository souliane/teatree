"""The Kubernetes termination reason has one reader across the run placement paths."""

import ast
from pathlib import Path


def test_one_reader_classifies_a_memory_killed_run_pod() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "teatree" / "agent_sandbox"
    readers = []
    for path in root.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for function in (node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef)):
            if any(isinstance(node, ast.Constant) and node.value == "OOMKilled" for node in ast.walk(function)):
                readers.append((path.name, function.name))
    assert readers == [("job_placement.py", "lost_because")]
