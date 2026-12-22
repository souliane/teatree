"""GitLab ticket assessments have one place to confirm that the named branch is missing."""

import ast
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2] / "src" / "teatree" / "backends" / "gitlab"


def test_branch_absence_has_one_decision_and_reads_the_branch_itself() -> None:
    decisions = []
    for path in BACKEND.glob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for function in (
            node for node in ast.walk(tree) if isinstance(node, ast.FunctionDef) and "branch" in node.name
        ):
            for node in ast.walk(function):
                if isinstance(node, ast.Dict) and any(
                    isinstance(key, ast.Constant)
                    and key.value == "exists"
                    and isinstance(value, ast.Constant)
                    and value.value is False
                    for key, value in zip(node.keys, node.values, strict=True)
                ):
                    decisions.append((path.name, function.name))
                    assert any(
                        isinstance(call, ast.Call)
                        and isinstance(call.func, ast.Name)
                        and call.func.id == "_branch_exists"
                        for call in ast.walk(function)
                    )
    assert decisions == [("issue_relations.py", "compare_branch")]
