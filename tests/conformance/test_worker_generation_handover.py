"""One generation handover owns predecessor retirement and displacement."""

import ast

from tests.conformance._src_tree import SRC_DIR, parsed_file


def test_a_generation_displaces_its_predecessor_only_at_handover() -> None:
    sources = [
        SRC_DIR / "core/models/worker_generation.py",
        SRC_DIR / "core/management/commands/worker.py",
        *(SRC_DIR / "loop").glob("*generation*.py"),
        *(SRC_DIR / "loops").glob("*worker*.py"),
    ]
    owners = [
        path.relative_to(SRC_DIR).as_posix()
        for path in sources
        for node in ast.walk(parsed_file(path))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "fail_displaced"
    ]
    assert owners == ["core/models/worker_generation.py"]
