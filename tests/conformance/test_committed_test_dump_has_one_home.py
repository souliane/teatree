"""Where a repository commits its migrated test database is declared on its ``repos`` row; no source names a dump."""

import ast

from tests.conformance._src_tree import SRC_DIR, src_modules


def _names_a_dump(tree: ast.Module) -> bool:
    return any(
        isinstance(node, ast.Constant) and isinstance(node.value, str) and "sql.gz" in node.value
        for node in ast.walk(tree)
    )


def test_no_source_module_names_a_committed_dump() -> None:
    assert [path.relative_to(SRC_DIR).as_posix() for path, tree in src_modules() if _names_a_dump(tree)] == []


def test_a_named_dump_is_seen() -> None:
    assert _names_a_dump(ast.parse('GLOB = "ci/schema-dump.*sql.gz"'))
    assert not _names_a_dump(ast.parse("GLOB = row.ci_dump_glob"))
