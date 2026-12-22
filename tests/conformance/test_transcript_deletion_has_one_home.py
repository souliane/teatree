"""Transcripts are deleted by one sweep, reached through one entry point, over roots named in one module."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files, relative_modules, walk_nodes

SRC = Path(__file__).resolve().parents[2] / "src"
SWEEP = "teatree/loops/dream/transcript_sweep.py"
ENTRY = "teatree/loop/transcript_reclaim_step.py"
ROOTS = "teatree/loops/dream/transcript_files.py"
RUN_STORE = "/run/factory-agent-sessions"


def _name(node: ast.AST) -> str:
    func = getattr(node, "func", None)
    return getattr(node, "name", "") or getattr(func, "attr", "") or getattr(func, "id", "")


def _named(tree: ast.Module, *kinds: type[ast.AST]) -> set[str]:
    return {_name(node) for node in walk_nodes(tree) if isinstance(node, kinds)}


def test_one_module_defines_the_transcript_sweep_and_one_entry_point_calls_it() -> None:
    modules = relative_modules(SRC)
    defining = {path for path, tree in modules.items() if "sweep_transcripts" in _named(tree, ast.FunctionDef)}
    calling = {path for path, tree in modules.items() if "sweep_transcripts" in _named(tree, ast.Call)}

    assert (defining, calling) == ({SWEEP}, {ENTRY})


def test_the_run_store_is_named_by_the_transcript_roots_alone() -> None:
    naming = {str(path.relative_to(SRC)) for path in python_files(SRC) if RUN_STORE in path.read_text(encoding="utf-8")}

    assert naming == {ROOTS}
