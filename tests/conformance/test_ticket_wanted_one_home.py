"""One pre-start check: one verdict set, one writer of the stored verdict, one caller of the judge kind."""

import ast
from pathlib import Path

from tests.conformance._src_tree import modules_without_migrations, walk_nodes

SRC = Path(__file__).resolve().parents[2] / "src"
RECORD_HOME = "teatree/core/models/ticket_wanted_record.py"
JUDGE_HOME = "teatree/agents/ticket_wanted.py"
STORED_KEY = "wanted_verdict"
VERDICT_WORDS = {"DUPLICATE_OF", "CONSOLIDATE_INTO", "WAIT_FOR"}
# Older keyword deciders the pre-start step replaces; listed so a NEW one fails, removed as each is retired.
LEGACY_DECIDERS = {"teatree/ticket_intake/intake_start_gate.py"}


def _modules() -> list[tuple[str, ast.Module]]:
    return [(str(path.relative_to(SRC)), tree) for path, tree in modules_without_migrations(SRC)]


def _strings(tree: ast.Module) -> set[str]:
    return {node.value for node in walk_nodes(tree) if isinstance(node, ast.Constant) and isinstance(node.value, str)}


def test_only_the_record_home_names_the_stored_verdict_key() -> None:
    offenders = [name for name, tree in _modules() if STORED_KEY in _strings(tree) and name != RECORD_HOME]
    assert not offenders, f"a second module reads or writes the pre-start verdict: {offenders}"


def test_only_the_record_home_defines_the_verdict_set() -> None:
    offenders = [
        name
        for name, tree in _modules()
        if _strings(tree) >= VERDICT_WORDS and name not in {RECORD_HOME, *LEGACY_DECIDERS}
    ]
    assert not offenders, f"a second pre-start verdict set: {offenders}"


def _calls_judge(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "judge"
        for node in walk_nodes(tree)
    )


def _names_the_kind(tree: ast.Module) -> bool:
    return "ticket_wanted" in _strings(tree) or any(
        isinstance(node, ast.Attribute) and node.attr == "TICKET_WANTED" for node in ast.walk(tree)
    )


def test_only_the_judge_home_judges_the_ticket_wanted_kind() -> None:
    callers = [name for name, tree in _modules() if _names_the_kind(tree) and _calls_judge(tree)]
    assert callers == [JUDGE_HOME], f"a second module judges whether a ticket is wanted: {callers}"
