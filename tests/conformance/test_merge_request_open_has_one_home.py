"""Every way the factory opens a merge request has named homes; a route outside them is a second implementation.

It walks the whole of ``src``: the push option lives in the overlay, which the core lane's walks leave out.
"""

import ast
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple

import pytest

from tests.conformance._src_tree import relative_modules, walk_nodes

SRC = Path(__file__).resolve().parents[2] / "src"
COMMANDS = "teatree/core/management/commands"
_POSTS = {"post", "post_json", "post_response", "post_status"}


class Route(NamedTuple):
    name: str
    uses: Callable[[ast.Module], bool]
    homes: frozenset[str]
    planted: str


def _calls_create_pr(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "create_pr"
        for node in walk_nodes(tree)
    )


def _names_the_push_option(tree: ast.Module) -> bool:
    return any(isinstance(node, ast.Constant) and node.value == "merge_request.create" for node in walk_nodes(tree))


def _builds_a_glab_mr_create(tree: ast.Module) -> bool:
    argv = ("glab", "mr", "create")
    for node in walk_nodes(tree):
        if isinstance(node, ast.List | ast.Tuple):
            words = [element.value if isinstance(element, ast.Constant) else None for element in node.elts]
            if any(tuple(words[start : start + 3]) == argv for start in range(len(words))):
                return True
    return False


def _imports_the_verified_create(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.ImportFrom) and any(alias.name == "create_verified_pr" for alias in node.names)
        for node in walk_nodes(tree)
    )


def _ends_in_merge_requests(endpoint: ast.expr) -> bool:
    last = endpoint.values[-1] if isinstance(endpoint, ast.JoinedStr) and endpoint.values else endpoint
    return isinstance(last, ast.Constant) and isinstance(last.value, str) and last.value.endswith("merge_requests")


def _posts_to_merge_requests(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _POSTS
        and node.args
        and _ends_in_merge_requests(node.args[0])
        for node in walk_nodes(tree)
    )


ROUTES = (
    Route(
        "the host's create",
        _calls_create_pr,
        frozenset({f"{COMMANDS}/_ensure_pr.py", "teatree/core/runners/ship.py", "teatree/core/push/fast_push.py"}),
        "def go(host, spec):\n    return host.create_pr(spec)\n",
    ),
    Route(
        "the sanctioned create of the ensure-pr routes",
        _imports_the_verified_create,
        frozenset({f"{COMMANDS}/_ensure_pr_remote.py", f"{COMMANDS}/_workspace/salvage.py"}),
        "from teatree.core.management.commands._ensure_pr import create_verified_pr\n",
    ),
    Route(
        "the push option that opens a merge request",
        _names_the_push_option,
        frozenset({"teatree/hooks/push_options.py"}),
        "OPTIONS = ('merge_request.create',)\n",
    ),
    Route(
        "the glab command",
        _builds_a_glab_mr_create,
        frozenset({"teatree/core/push/fast_push.py"}),
        "ARGV = ['glab', 'mr', 'create', '--yes']\n",
    ),
    Route(
        "the REST create",
        _posts_to_merge_requests,
        frozenset({"teatree/backends/gitlab/pr_create.py"}),
        "def go(api, project):\n    return api.post_json(f'projects/{project}/merge_requests', {})\n",
    ),
)


def _modules() -> dict[str, ast.Module]:
    return relative_modules(SRC)


@pytest.mark.parametrize("route", ROUTES, ids=lambda route: route.name)
def test_a_route_is_used_in_its_named_homes_only(route: Route) -> None:
    using = {relative for relative, tree in _modules().items() if route.uses(tree)}

    assert using == route.homes, f"{route.name}: outside its homes {sorted(using - route.homes)}"


@pytest.mark.parametrize("route", ROUTES, ids=lambda route: route.name)
def test_the_rule_sees_a_planted_second_route(route: Route) -> None:
    assert route.uses(ast.parse(route.planted))


def test_the_hooks_that_detect_a_raw_create_are_not_openers() -> None:
    detector = ast.parse("ELIGIBLE = {('mr', 'create'), ('issue', 'create')}\nNOTE = 'glab mr create'\n")

    assert not _builds_a_glab_mr_create(detector)
