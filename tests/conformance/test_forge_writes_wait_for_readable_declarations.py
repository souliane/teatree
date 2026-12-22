"""No forge write goes out while the declared repositories cannot be read or checked, decided in one place.

``closed_projects.declarations_refusal`` is that place. The forge writer's server asks it as the first step of
``_answering``, the one funnel each of its POST views answers through; ``ForgeWriteGuard`` asks it
before every in-process REST write, and ``ForgeWriterRelay.owner_verb`` asks the same call as an early exit.
"""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_file, relative_modules

_NAME = "declarations_refusal"
_HOME = "config/closed_projects.py"
_VIEWS = "forge_writer/views.py"
_FUNNEL = "_answering"
_ASKERS = {"forge_writes/guard.py", "forge_writer/relay.py", _VIEWS}


def _modules(root: Path) -> list[tuple[str, ast.Module]]:
    return list(relative_modules(root).items())


def _called(node: ast.AST) -> str:
    return getattr(node.func, "id", getattr(node.func, "attr", "")) if isinstance(node, ast.Call) else ""


def _defines(tree: ast.Module) -> bool:
    return any(isinstance(node, ast.FunctionDef) and node.name == _NAME for node in ast.walk(tree))


def _asks(tree: ast.AST) -> bool:
    return any(_called(node) == _NAME for node in ast.walk(tree))


def _functions(tree: ast.Module) -> dict[str, ast.FunctionDef]:
    return {node.name: node for node in tree.body if isinstance(node, ast.FunctionDef)}


def _post_views(tree: ast.Module) -> list[ast.FunctionDef]:
    return [
        node
        for node in _functions(tree).values()
        if any(getattr(decorator, "id", "") == "require_POST" for decorator in node.decorator_list)
    ]


def _first_step_asks(funnel: ast.FunctionDef, functions: dict[str, ast.FunctionDef]) -> bool:
    guarded = next(statement for statement in funnel.body if isinstance(statement, ast.Try))
    first = guarded.body[0]
    helper = functions.get(_called(first.value)) if isinstance(first, ast.Expr) else None
    return _asks(first) or (helper is not None and _asks(helper))


def test_the_refusal_has_one_definition() -> None:
    assert {path for path, tree in _modules(SRC_DIR) if _defines(tree)} == {_HOME}


def test_the_writer_server_the_guard_and_the_relay_ask_it_and_nothing_else_does() -> None:
    assert {path for path, tree in _modules(SRC_DIR) if _asks(tree)} == _ASKERS


def test_every_writer_entry_answers_through_the_funnel_whose_first_step_asks_it() -> None:
    functions = _functions(parsed_file(SRC_DIR / _VIEWS))
    views = _post_views(parsed_file(SRC_DIR / _VIEWS))

    assert {view.name for view in views} >= {"write", "upload", "owner_verb", "merge_record"}
    assert all(any(_called(node) == _FUNNEL for node in ast.walk(view)) for view in views)
    assert _first_step_asks(functions[_FUNNEL], functions)


def test_github_reads_and_comment_exemptions_share_the_issue_path_parser() -> None:
    functions = _functions(parsed_file(SRC_DIR / "backends/github/issue_refs.py"))
    for reader in ("parse_issue_ref", "comment_issue_number"):
        assert any(_called(node) == "_issue_ref" for node in ast.walk(functions[reader]))


def test_the_scan_sees_a_second_definition_and_a_funnel_that_does_not_ask(tmp_path: Path) -> None:
    (tmp_path / "copy.py").write_text(
        f"def {_NAME}() -> str:\n    return ''\n\n\n"
        f"def {_FUNNEL}(handle):\n    try:\n        return handle()\n    except ValueError:\n        return None\n"
    )

    [(_, tree)] = _modules(tmp_path)

    assert _defines(tree)
    assert not _first_step_asks(_functions(tree)[_FUNNEL], _functions(tree))
