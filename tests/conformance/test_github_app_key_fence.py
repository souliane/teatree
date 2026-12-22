"""The App's private key is named where it is registered, minted from, written or confirmed, and nowhere else."""

import ast

from tests.conformance._src_tree import every_src_module

_KEY = "GITHUB_APP_KEY"
_ALLOWED = {
    "teatree/secret_store/secret_registry.py",
    "teatree/forge_writer/github_read_tokens.py",
    "teatree/forge_writer/github_app_tokens.py",
    "teatree/ops/management/commands/github_app.py",
}


def _names_the_key(tree: ast.Module) -> bool:
    return any(
        (isinstance(node, ast.Name) and node.id == _KEY) or (isinstance(node, ast.alias) and node.name == _KEY)
        for node in ast.walk(tree)
    )


def test_the_app_key_is_named_only_where_it_is_registered_minted_written_or_confirmed() -> None:
    naming = {path for path, tree in every_src_module() if _names_the_key(tree)}

    assert naming <= _ALLOWED
    assert "teatree/forge_writer/github_read_tokens.py" in naming


def test_a_second_reader_is_seen() -> None:
    assert _names_the_key(ast.parse("from teatree.secret_store.secret_registry import GITHUB_APP_KEY"))
