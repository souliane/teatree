"""The latest pipeline of a ref is read in one place, so the three callers that need it cannot drift apart."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, src_modules

_HOME = "teatree/backends/gitlab/ci.py"


def _relative(path: Path) -> str:
    return path.relative_to(SRC_DIR.parent).as_posix()


def _asks_for_the_latest_pipeline_of_a_ref(tree: ast.Module) -> bool:
    for node in ast.walk(tree):
        if not isinstance(node, ast.Dict):
            continue
        query = {
            key.value: value for key, value in zip(node.keys, node.values, strict=True) if isinstance(key, ast.Constant)
        }
        if (
            set(query) == {"ref", "per_page"}
            and isinstance(query["per_page"], ast.Constant)
            and query["per_page"].value == 1
        ):
            return True
    return False


def test_only_the_gitlab_ci_backend_builds_the_latest_pipeline_query() -> None:
    assert [_relative(path) for path, tree in src_modules() if _asks_for_the_latest_pipeline_of_a_ref(tree)] == [_HOME]


def test_a_second_copy_of_the_query_is_seen_and_a_different_pipeline_query_is_not() -> None:
    assert _asks_for_the_latest_pipeline_of_a_ref(ast.parse("urlencode({'ref': target, 'per_page': 1})"))
    assert not _asks_for_the_latest_pipeline_of_a_ref(
        ast.parse("urlencode({'ref': ref, 'status': s, 'per_page': 100})")
    )
    assert not _asks_for_the_latest_pipeline_of_a_ref(ast.parse("urlencode({'ref': ref, 'per_page': 100})"))
