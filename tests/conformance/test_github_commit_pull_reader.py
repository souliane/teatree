"""Listing pull requests that contain a commit has one paginated GitHub reader."""

import ast
from pathlib import Path


def test_commit_associations_have_one_git_hub_reader() -> None:
    root = Path(__file__).resolve().parents[2] / "src" / "teatree" / "backends" / "github"
    homes = []
    for path in root.glob("*.py"):
        source = path.read_text(encoding="utf-8")
        for node in ast.walk(ast.parse(source)):
            if isinstance(node, ast.JoinedStr):
                parts = [part.value for part in node.values if isinstance(part, ast.Constant)]
                if "/commits/" in parts and any(str(part).startswith("/pulls") for part in parts):
                    homes.append(path.name)
    assert homes == ["branch_reads.py"]
