"""Find the refusal strings in a source tree: what an action is refused with, as raised, written to stderr or returned."""

import ast
import re
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

MARKERS = re.compile(
    r"owner[- ]only|human[- ]only|ask the owner|only the owner|owner decides|owner approval|human at a terminal"
    r"|owner must|owner's own answer|owner's to decide",
    re.IGNORECASE,
)
GRANT_ROUTE = re.compile(r"recorded owner grant|grant record|reply on Slack", re.IGNORECASE)
_REFUSAL_NAME = re.compile(r"reason|refus|deny|denial|block|route|message|msg|problem|detail", re.IGNORECASE)
_REFUSING_FUNCTION = re.compile(r"reason|refus|deny|denial|problem|message", re.IGNORECASE)


@dataclass(frozen=True, slots=True)
class RefusalString:
    path: str
    line: int
    text: str


def _text(node: ast.AST) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    if isinstance(node, ast.JoinedStr):
        return "".join(part.value if isinstance(part, ast.Constant) else "{}" for part in node.values)  # ty: ignore[invalid-argument-type]
    return None


def _strings_under(node: ast.AST) -> Iterator[tuple[int, str]]:
    """Each whole string under *node*; the pieces of an f-string are read as one string, not separately."""
    if (text := _text(node)) is not None:
        yield node.lineno, text  # ty: ignore[unresolved-attribute]
        return
    for child in ast.iter_child_nodes(node):
        yield from _strings_under(child)


def _is_stderr_write(call: ast.Call) -> bool:
    function = call.func
    if isinstance(function, ast.Attribute) and function.attr == "write":
        return isinstance(function.value, ast.Attribute) and function.value.attr == "stderr"
    is_echo = isinstance(function, ast.Attribute) and function.attr == "echo"
    return is_echo and any(
        keyword.arg == "err" and isinstance(keyword.value, ast.Constant) and keyword.value.value is True
        for keyword in call.keywords
    )


def _assigned_names(node: ast.Assign | ast.AnnAssign) -> list[str]:
    targets = node.targets if isinstance(node, ast.Assign) else [node.target]
    return [target.id for target in targets if isinstance(target, ast.Name)]


def _refusal_nodes(tree: ast.Module) -> Iterator[ast.AST]:
    for function in (n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)):
        if _REFUSING_FUNCTION.search(function.name):
            yield from (n.value for n in ast.walk(function) if isinstance(n, ast.Return) and n.value is not None)
    for node in ast.walk(tree):
        if isinstance(node, ast.Raise) and node.exc is not None:
            yield node.exc
        elif isinstance(node, ast.Call) and _is_stderr_write(node):
            yield node
        elif (
            isinstance(node, ast.Assign | ast.AnnAssign)
            and node.value is not None
            and any(_REFUSAL_NAME.search(name) for name in _assigned_names(node))
        ):
            yield node.value


def refusal_strings(source: str, path: str = "<source>") -> list[RefusalString]:
    tree = ast.parse(source)
    found = {(line, text) for node in _refusal_nodes(tree) for line, text in _strings_under(node)}
    return [RefusalString(path, line, text) for line, text in sorted(found)]


def marker_refusals_without_the_grant_route(roots: list[Path]) -> list[RefusalString]:
    return [
        refusal
        for root in roots
        for path in sorted(root.rglob("*.py"))
        for refusal in refusal_strings(path.read_text(encoding="utf-8"), str(path))
        if MARKERS.search(refusal.text) and not GRANT_ROUTE.search(refusal.text)
    ]
