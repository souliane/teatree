"""No chat message is posted from inside a database transaction, where a rollback and its retry would post it twice."""

import ast

from tests.conformance._src_tree import SRC_DIR, src_modules

_CHAT_WRITES = frozenset({"post_message", "post_reply", "update_message", "react", "post_routed", "react_routed"})


def _is_transaction(node: ast.AST) -> bool:
    if isinstance(node, ast.With | ast.AsyncWith):
        return any("atomic" in ast.unparse(item.context_expr) for item in node.items)
    if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
        return any("atomic" in ast.unparse(decorator) for decorator in node.decorator_list)
    return False


def _chat_writes_in_transactions(tree: ast.AST) -> list[int]:
    return sorted(
        call.lineno
        for block in ast.walk(tree)
        if _is_transaction(block)
        for call in ast.walk(block)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Attribute) and call.func.attr in _CHAT_WRITES
    )


def test_no_module_posts_to_chat_inside_a_transaction() -> None:
    assert [
        f"{path.relative_to(SRC_DIR).as_posix()}:{line}"
        for path, tree in src_modules()
        for line in _chat_writes_in_transactions(tree)
    ] == []


def test_the_scan_sees_a_post_in_a_with_block_and_in_an_atomic_function() -> None:
    planted = ast.parse(
        "with transaction.atomic():\n    backend.post_reply(channel=c, ts=t, text=x)\n"
        "@transaction.atomic\ndef header():\n    backend.post_message(channel=c, text=x)\n"
        "backend.post_message(channel=c, text=x)\n"
    )

    assert _chat_writes_in_transactions(planted) == [2, 5]
