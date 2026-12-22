"""A credential reaches git only on its pipe or in a lane's environment, never in an argument list, a URL or a text.

What a token source returns (a handle's value or git login, the App's read token, the bot's, the ladder's direct
pick), directly or through a name it was assigned to in the same function, is never an element of a list or tuple
literal (a command line), never formatted into an f-string and never concatenated into a string.
"""

import ast

import pytest

from tests.conformance._src_tree import every_src_module

TOKEN_SOURCES = frozenset({"git_login", "value", "app_read_token", "factory_bot_token", "direct_token", "read_token"})


def _called(call: ast.Call) -> str:
    func = call.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


def _is_source(node: ast.AST) -> bool:
    if not isinstance(node, ast.Call) or _called(node) not in TOKEN_SOURCES:
        return False
    # `.value()` with arguments is some other object's accessor, never a token handle's.
    return _called(node) != "value" or not (node.args or node.keywords)


def _carries(node: ast.AST, tainted: frozenset[str]) -> bool:
    if isinstance(node, ast.Starred):
        return _carries(node.value, tainted)
    if isinstance(node, ast.Name):
        return node.id in tainted
    if isinstance(node, ast.JoinedStr):
        return any(_carries(part.value, tainted) for part in node.values if isinstance(part, ast.FormattedValue))
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        return _carries(node.left, tainted) or _carries(node.right, tainted)
    return _is_source(node)


def _tainted(function: ast.AST) -> frozenset[str]:
    names = {
        target.id
        for node in ast.walk(function)
        if isinstance(node, ast.Assign) and _is_source(node.value)
        for target in node.targets
        if isinstance(target, ast.Name)
    }
    names |= {
        node.target.id for node in ast.walk(function) if isinstance(node, ast.NamedExpr) and _is_source(node.value)
    }
    return frozenset(names)


def token_leaks(tree: ast.Module) -> list[int]:
    lines: set[int] = set()
    for function in ast.walk(tree):
        if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        tainted = _tainted(function)
        for node in ast.walk(function):
            listed = isinstance(node, ast.List | ast.Tuple) and any(_carries(item, tainted) for item in node.elts)
            if listed or (isinstance(node, ast.JoinedStr | ast.BinOp) and _carries(node, tainted)):
                lines.add(node.lineno)
    return sorted(lines)


def test_no_source_module_puts_a_token_in_an_argument_list_a_url_or_a_text() -> None:
    assert {path: lines for path, tree in every_src_module() if (lines := token_leaks(tree))} == {}


@pytest.mark.parametrize(
    ("source", "leaks"),
    [
        ('def f(h):\n    return ["git", "-c", h.value()]', True),
        ('def f(repo):\n    token = app_read_token(repo)\n    return ["git", "clone", token]', True),
        (
            'def f(repo):\n    if token := factory_bot_token():\n        return f"https://x:{token}@github.com/{repo}"',
            True,
        ),
        ('def f(i):\n    return "https://oauth2:" + i.credential().value() + "@gitlab.com"', True),
        ('def f(h):\n    return ("git", *[h.git_login()])', True),
        ('def f(h):\n    return {"FACTORY_GITHUB_PUSH_TOKEN": h.value()}', False),
        ("def f(h):\n    sys.stdout.write(h.git_login())", False),
        ("def f(h, log):\n    return [log(h.value())]", False),
        ('def f(field):\n    return [field.value("default")]', False),
    ],
    ids=["argv", "assigned then argv", "url", "concatenated", "starred", "env", "pipe", "nested call", "other value"],
)
def test_the_rule_sees_a_token_in_an_argument_list_a_url_or_a_text_and_nothing_else(
    source: str, *, leaks: bool
) -> None:
    assert bool(token_leaks(ast.parse(source))) is leaks
