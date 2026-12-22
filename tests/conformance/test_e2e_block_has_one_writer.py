"""An e2e block outside the factory is recorded only by the stating path, which publishes the MR note first."""

import ast

from tests.conformance._src_tree import SRC_DIR, src_modules

_WRITER = "core/evidence/e2e_block_statement.py"


def calls_record_block(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call)
        and (getattr(node.func, "id", None) == "record_block" or getattr(node.func, "attr", None) == "record_block")
        for node in ast.walk(tree)
    )


def test_only_the_stating_path_records_a_block() -> None:
    sites = {path.relative_to(SRC_DIR).as_posix() for path, tree in src_modules() if calls_record_block(tree)}
    assert sites == {_WRITER}


def test_a_planted_call_is_seen() -> None:
    assert calls_record_block(ast.parse("record_block(ticket, head, entry)"))
    assert calls_record_block(ast.parse("e2e_blocked_outside.record_block(ticket, head, entry)"))
