"""AST audit: a locked read only excludes writers inside ``transaction.atomic()``.

``select_for_update()`` on PostgreSQL takes row locks held to the end of the enclosing
transaction, and Django raises ``TransactionManagementError`` when it runs outside one. This
module walks ``src/teatree`` and reports every locked read that no ``atomic()`` visibly
encloses, so the mistake is found by a lint instead of by the first request that reaches it.

Never-lockout: a helper whose CALLER owns the transaction declares that contract
with a same-line :data:`CALLER_ATOMIC_PRAGMA` comment. The exemption is per call
site and visible in the diff that introduces it; the conformance lane pins the
set of exempted helpers so it cannot grow silently.
"""

import ast
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

#: Same-line marker declaring that the enclosing helper's caller holds the
#: ``transaction.atomic()`` for the whole read-modify-write.
CALLER_ATOMIC_PRAGMA = "select-for-update: caller-atomic"

_FUNCTION_NODES = (ast.FunctionDef, ast.AsyncFunctionDef, ast.Lambda)


class Coverage(StrEnum):
    """How a locked read obtains the exclusion it names."""

    ATOMIC_BLOCK = "atomic_block"
    ATOMIC_DECORATOR = "atomic_decorator"
    CALLER_CONTRACT = "caller_contract"
    NONE = "none"


@dataclass(frozen=True)
class LockedRead:
    """One ``select_for_update()`` call site and the exclusion behind it."""

    path: Path
    lineno: int
    enclosing: str
    coverage: Coverage


def _is_atomic(node: ast.expr) -> bool:
    """True for ``transaction.atomic``/``atomic``, called or bare."""
    target = node.func if isinstance(node, ast.Call) else node
    if isinstance(target, ast.Attribute):
        return target.attr == "atomic"
    return isinstance(target, ast.Name) and target.id == "atomic"


def _is_locked_read(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "select_for_update"


def _parent_map(tree: ast.Module) -> dict[ast.AST, ast.AST]:
    return {child: parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}


def _ancestors(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> Iterator[ast.AST]:
    current = node
    while current in parents:
        current = parents[current]
        yield current


def _enclosing_name(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> str:
    for ancestor in _ancestors(node, parents):
        if isinstance(ancestor, _FUNCTION_NODES):
            return getattr(ancestor, "name", "<lambda>")
    return "<module>"


def _coverage(node: ast.AST, parents: dict[ast.AST, ast.AST]) -> Coverage:
    """Resolve the enclosing ``atomic()``, stopping at the function boundary.

    A nested function or lambda does NOT inherit an outer ``with atomic()``: it
    may be called long after that block committed, so the search stops at its
    own ``def`` and considers only that function's decorators.
    """
    for ancestor in _ancestors(node, parents):
        if isinstance(ancestor, ast.With | ast.AsyncWith) and any(
            _is_atomic(item.context_expr) for item in ancestor.items
        ):
            return Coverage.ATOMIC_BLOCK
        if isinstance(ancestor, _FUNCTION_NODES):
            decorators = getattr(ancestor, "decorator_list", [])
            return Coverage.ATOMIC_DECORATOR if any(_is_atomic(d) for d in decorators) else Coverage.NONE
    return Coverage.NONE


def _declares_caller_contract(lines: list[str], node: ast.Call) -> bool:
    span = lines[node.lineno - 1 : (node.end_lineno or node.lineno)]
    return any(CALLER_ATOMIC_PRAGMA in line for line in span)


def audit_source(source: str, path: Path) -> list[LockedRead]:
    """Census every locked read in *source*, in file order."""
    tree = ast.parse(source, filename=str(path))
    parents = _parent_map(tree)
    lines = source.splitlines()
    sites: list[LockedRead] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not _is_locked_read(node):
            continue
        coverage = _coverage(node, parents)
        if coverage is Coverage.NONE and _declares_caller_contract(lines, node):
            coverage = Coverage.CALLER_CONTRACT
        sites.append(
            LockedRead(
                path=path,
                lineno=node.lineno,
                enclosing=_enclosing_name(node, parents),
                coverage=coverage,
            )
        )
    return sorted(sites, key=lambda site: site.lineno)


def audit_file(path: Path) -> list[LockedRead]:
    return audit_source(path.read_text(encoding="utf-8"), path)


def audit_tree(roots: Iterable[Path]) -> list[LockedRead]:
    """Census every locked read under *roots*."""
    sites: list[LockedRead] = []
    for root in roots:
        if not root.is_dir():
            continue
        for path in sorted(root.rglob("*.py")):
            sites.extend(audit_file(path))
    return sites


def violation_reason(site: LockedRead) -> str:
    """Why *site* is not covered by an enclosing transaction; empty when it is."""
    if site.coverage is Coverage.NONE:
        return "outside transaction.atomic() — PostgreSQL raises, and no row lock would be held"
    return ""


def violations(sites: Iterable[LockedRead]) -> list[LockedRead]:
    return [site for site in sites if violation_reason(site)]


def render(site: LockedRead) -> str:
    reason = violation_reason(site) or f"covered by transaction.atomic() ({site.coverage.value})"
    return f"{site.path}:{site.lineno} in {site.enclosing}() — {reason}"
