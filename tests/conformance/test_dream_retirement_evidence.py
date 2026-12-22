"""Only the locked retirement transition may release a memory source."""

from tests.conformance._src_tree import SRC_DIR, calls, src_modules


def test_source_cleanup_is_handed_to_the_retirement_transition() -> None:
    direct_calls = [
        path.relative_to(SRC_DIR) for path, tree in src_modules() if calls(tree, "delete_source_memory_files")
    ]
    assert direct_calls == []
