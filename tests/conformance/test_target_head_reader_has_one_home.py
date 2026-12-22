import ast

from tests.conformance._src_tree import every_src_module

_READER_HOME = "teatree/core/worktree/branch_currency.py"
#: Fetches its target branch to measure lineage against it, and reads no head from it.
_LINEAGE_FETCH = ("teatree/core/merge/git_lineage.py", "fetch_base_and_heads")


def _strings(node: ast.AST) -> set[str]:
    return {sub.value for sub in ast.walk(node) if isinstance(sub, ast.Constant) and isinstance(sub.value, str)}


def _called_names(node: ast.AST) -> set[str]:
    return {
        call.func.id if isinstance(call.func, ast.Name) else call.func.attr
        for call in ast.walk(node)
        if isinstance(call, ast.Call) and isinstance(call.func, ast.Name | ast.Attribute)
    }


def _reads_a_tracking_head(function: ast.FunctionDef | ast.AsyncFunctionDef) -> bool:
    strings = _strings(function)
    fetches = "fetch" in strings or any(name.startswith("fetch") for name in _called_names(function))
    return fetches and "rev-parse" in strings and any("refs/remotes/" in text for text in strings)


def test_only_branch_currency_fetches_and_reads_a_target_branch_head() -> None:
    readers = [
        (path, node.name)
        for path, tree in every_src_module()
        if path != _READER_HOME
        for node in ast.walk(tree)
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and _reads_a_tracking_head(node)
    ]

    assert readers == [_LINEAGE_FETCH]


def test_the_target_head_reader_reads_through_the_replace_free_runner() -> None:
    tree = dict(every_src_module())[_READER_HOME]
    reader = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "fetch_target_head")

    assert "replace_free_runner" in _called_names(reader)


def test_the_current_branch_tip_reads_its_tracking_ref_through_the_one_reader() -> None:
    tree = dict(every_src_module())[_READER_HOME]
    tip = next(node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name == "_current_branch_tip")

    assert "tracking_head" in _called_names(tip)
    assert not any(isinstance(node, ast.JoinedStr) and "refs/remotes/" in ast.unparse(node) for node in ast.walk(tip))
