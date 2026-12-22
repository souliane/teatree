"""A module that reads a git remote's repository identity reads it through ``hooks.remote_address`` only."""

import ast

import pytest

from tests.conformance._src_tree import SRC_DIR, parsed_file

_IDENTITY_READERS = (
    "core/worktree/branch_owner.py",
    "core/intake/repo_scope.py",
    "core/worktree/stuck_pr_notice.py",
    "core/models/rubric_delivery.py",
)
_OTHER_REMOTE_PARSERS = frozenset(
    {
        "host_from_remote",
        "slug_from_remote",
        "remote_slug",
        "forge_from_remote",
        "web_base_from_remote",
        "ssh_alias_hostname",
    }
)


def _named(tree: ast.Module) -> set[str]:
    named: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            named.add(node.id)
        elif isinstance(node, ast.Attribute):
            named.add(node.attr)
        elif isinstance(node, ast.ImportFrom):
            named.update(alias.name for alias in node.names)
        elif isinstance(node, ast.Constant) and node.value == "teatree.utils.git_remote":
            named.add(node.value)
    return named


@pytest.mark.parametrize("module", _IDENTITY_READERS)
def test_an_identity_reader_parses_a_remote_only_through_remote_address(module: str) -> None:
    named = _named(parsed_file(SRC_DIR / module))

    assert named & (_OTHER_REMOTE_PARSERS | {"teatree.utils.git_remote"}) == set()


def test_the_rule_sees_a_second_parser() -> None:
    planted = ast.parse("from teatree.utils.git_remote import slug_from_remote\nslug_from_remote(origin)\n")

    assert _named(planted) & _OTHER_REMOTE_PARSERS == {"slug_from_remote"}
