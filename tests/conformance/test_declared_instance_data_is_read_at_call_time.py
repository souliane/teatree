"""The repositories an instance declares come from its one ``repos`` row, read at call time through one home.

``teatree.config.repos_row`` reads and checks the row; ``teatree.seam_default.repos.declared_repos`` types it and
derives every view once. No other module reads the row, derives a view from a per-repository flag (so "product
repository", the bot-authored set and the owner-merge scope each have one derivation), or calls an accessor while it
is being imported (a module-level statement, a class body or a default argument).
"""

import ast
from collections.abc import Callable, Iterator
from pathlib import Path

import pytest

from tests.conformance._src_tree import REPO_ROOT, modules_without_migrations, walk_nodes

_ROW_HOME = "src/teatree/config/repos_row.py"
_TYPED_HOME = "src/teatree/seam_default/repos.py"
#: The modules allowed to read the row itself: its home, the typed home, and the readers that run without Django.
_ROW_READERS = frozenset(
    {
        _ROW_HOME,
        _TYPED_HOME,
        "src/teatree/forge_writer/rules/ruled.py",
        "src/teatree/forge_writes/bot_authored_repos.py",
        "src/teatree/config/closed_projects.py",
        "src/teatree/config/overlay_code_defaults.py",
        "src/teatree/config/registries.py",
        "src/teatree/agent_sandbox/git_guard.py",
        "src/teatree/agent_sandbox/git_guard_deployment.py",
        "src/teatree/agent_sandbox/declared_repos_read.py",
    }
)
_ROW_FUNCTIONS = frozenset({"declared_row", "read_row", "parse_row", "pin"})
#: The per-repository facts whose names say nothing else; only the two homes turn one into a view.
_FLAGS = frozenset(
    {
        "repo_actions",
        "protected_ci_files",
        "owner_merge",
        "merge_train",
        "mandatory_e2e",
        "merge_rules",
        "closed_exempt_issues",
    }
)
#: Facts whose names other objects carry too: flagged only when read on an item drawn from ``.repositories``.
_SHARED_NAMES = frozenset({"colleague", "closed", "kind", "review", "owner"})
_ACCESSORS = frozenset(
    {
        "declared_repos",
        "declared_row",
        "readable_declared_row",
        "bot_authored_slugs",
        "ruled_ci_files",
        "allows",
        "projects_allowing",
        "is_ruled_project",
        "read_row",
        "branch_prefix",
    }
)
_SCANNED_ROOTS = ("src", "hooks", "scripts")


def _scanned() -> Iterator[tuple[str, ast.Module]]:
    roots = (REPO_ROOT / root for root in _SCANNED_ROOTS)
    return ((path.relative_to(REPO_ROOT).as_posix(), tree) for path, tree in modules_without_migrations(*roots))


def _import_time_nodes(body: list[ast.stmt]) -> Iterator[ast.AST]:
    for statement in body:
        if isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef):
            defaults = (*statement.args.defaults, *statement.args.kw_defaults)
            yield from (*statement.decorator_list, *(default for default in defaults if default is not None))
        elif isinstance(statement, ast.ClassDef):
            yield from statement.decorator_list
            yield from _import_time_nodes(statement.body)
        else:
            yield statement


def _called(node: ast.AST) -> str:
    return ast.unparse(node.func).rpartition(".")[2] if isinstance(node, ast.Call) else ""


def row_reads(tree: ast.Module) -> list[str]:
    found = [
        f"line {node.lineno}: calls {_called(node)}" for node in walk_nodes(tree) if _called(node) in _ROW_FUNCTIONS
    ]
    found += [
        f"line {node.lineno}: reads the repos setting"
        for node in walk_nodes(tree)
        if _called(node).startswith("read_setting")
        and any(isinstance(arg, ast.Constant) and arg.value == "repos" for arg in node.args)  # type: ignore[attr-defined]
    ]
    return found


def _row_items(tree: ast.Module) -> Iterator[tuple[str, ast.AST]]:
    """Each name bound to an item of a ``.repositories`` iteration, with the node it is read in."""
    for node in walk_nodes(tree):
        loops = (
            node.generators if isinstance(node, ast.ListComp | ast.SetComp | ast.GeneratorExp | ast.DictComp) else []
        )
        if isinstance(node, ast.For):
            loops = [node]
        for loop in loops:
            if isinstance(loop.target, ast.Name) and ast.unparse(loop.iter).endswith("repositories"):
                yield loop.target.id, node


def flag_reads(tree: ast.Module) -> list[str]:
    found = [
        f"line {node.lineno}: reads .{node.attr}"
        for node in walk_nodes(tree)
        if isinstance(node, ast.Attribute) and node.attr in _FLAGS
    ]
    found += [
        f"line {node.lineno}: reads .{node.attr} of a declared repository"
        for name, scope in _row_items(tree)
        for node in ast.walk(scope)
        if isinstance(node, ast.Attribute)
        and node.attr in _SHARED_NAMES
        and isinstance(node.value, ast.Name)
        and node.value.id == name
    ]
    return found


def import_time_calls(tree: ast.Module) -> list[str]:
    return [
        f"line {node.lineno}: calls {_called(node)} at import"
        for top in _import_time_nodes(tree.body)
        for node in ast.walk(top)
        if _called(node) in _ACCESSORS
    ]


def test_only_the_homes_and_the_cold_readers_read_the_row() -> None:
    found = {
        relative: problems
        for relative, tree in _scanned()
        if relative not in _ROW_READERS
        if (problems := row_reads(tree))
    }

    assert found == {}


def test_each_per_repository_flag_becomes_a_view_in_the_homes_only() -> None:
    homes = {_ROW_HOME, _TYPED_HOME}
    found = {
        relative: problems for relative, tree in _scanned() if relative not in homes if (problems := flag_reads(tree))
    }

    assert found == {}


def test_no_module_reads_the_declarations_at_import() -> None:
    found = {relative: problems for relative, tree in _scanned() if (problems := import_time_calls(tree))}

    assert found == {}


@pytest.mark.parametrize(
    ("source", "check", "seen"),
    [
        ("PROJECT = declared_repos().factory_project", import_time_calls, True),
        ("class Scope:\n    SLUGS = bot_authored_slugs()", import_time_calls, True),
        ("def scan(slugs=frozenset(bot_authored_slugs())): ...", import_time_calls, True),
        ("def project():\n    return declared_repos().factory_project", import_time_calls, False),
        ("def own(slug):\n    return slug in bot_authored_slugs()", import_time_calls, False),
        (
            "def products():\n    return [r.project_path for r in declared_row().repositories if r.colleague]",
            flag_reads,
            True,
        ),
        ("def products():\n    return declared_repos().colleague_ci_files", flag_reads, False),
        ("def closed(f):\n    return f.closed", flag_reads, False),
        ("def row():\n    return declared_row()", row_reads, True),
        ("def row():\n    return read_setting('repos')", row_reads, True),
        ("def row():\n    return read_setting('overlays')", row_reads, False),
    ],
    ids=[
        "module-call",
        "class-body",
        "default-call",
        "call-time",
        "slugs",
        "second-product-derivation",
        "view",
        "other-closed",
        "row-call",
        "row-setting",
        "other-setting",
    ],
)
def test_a_violation_is_seen(source: str, check: Callable[[ast.Module], list[str]], *, seen: bool) -> None:
    assert bool(check(ast.parse(source))) is seen


def test_the_homes_exist() -> None:
    assert all((REPO_ROOT / home).is_file() for home in (_ROW_HOME, _TYPED_HOME, *_ROW_READERS))
    assert isinstance(Path(REPO_ROOT), Path)
