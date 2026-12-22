"""One owner matches a live command to its earlier receipt before admitting another delivery."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_modules


def test_only_the_receipt_owner_decides_a_command_id_was_reused_for_another_input() -> None:
    agents = SRC_DIR / "agents"
    owners = {
        (path.relative_to(agents).as_posix(), definition.name)
        for path, tree in parsed_modules(agents)
        for definition in tree.body
        if isinstance(definition, ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
        for node in ast.walk(definition)
        if isinstance(node, ast.Attribute) and node.attr == "DUPLICATE_MISMATCH"
    }
    assert owners == {("live_receipt.py", "LiveReceipts")}, owners


_DEFINITIONS = ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef
_THRESHOLD = "REFUSALS_BEFORE_RETIRING"
_RECEIPT_OWNER = {("agents/live_receipt.py", "<module>"), ("agents/live_receipt.py", "LiveReceipts")}


def _decides_retirement(node: ast.AST) -> bool:
    match node:
        case ast.Name(id=name) | ast.Attribute(attr=name) | ast.alias(name=name) if name == _THRESHOLD:
            return True
        case ast.Attribute(attr="retire_when_idle", ctx=ast.Store()):
            return True
    return False


def _retirement_deciders(root: Path) -> set[tuple[str, str]]:
    return {
        (path.relative_to(root).as_posix(), statement.name if isinstance(statement, _DEFINITIONS) else "<module>")
        for path, tree in parsed_modules(root)
        for statement in tree.body
        for node in ast.walk(statement)
        if _decides_retirement(node)
    }


def test_only_the_receipt_owner_counts_refusals_and_decides_a_session_retires() -> None:
    assert _retirement_deciders(SRC_DIR) == _RECEIPT_OWNER


def test_a_second_threshold_or_retirement_decision_anywhere_in_a_module_is_found(tmp_path: Path) -> None:
    (tmp_path / "other.py").write_text(
        f"{_THRESHOLD} = 3\n\nclass Other:\n    def stop(self) -> None:\n        self.retire_when_idle = True\n",
        encoding="utf-8",
    )

    assert _retirement_deciders(tmp_path) == {("other.py", "<module>"), ("other.py", "Other")}
