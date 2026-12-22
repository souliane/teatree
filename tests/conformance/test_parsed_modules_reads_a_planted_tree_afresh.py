"""A tree a test plants is read afresh each time, because pytest reuses the name of a removed ``tmp_path``."""

from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_modules


def test_a_planted_tree_that_changes_is_parsed_again(tmp_path: Path) -> None:
    (tmp_path / "first.py").write_text("one = 1\n", encoding="utf-8")
    assert [path.name for path, _tree in parsed_modules(tmp_path)] == ["first.py"]

    (tmp_path / "second.py").write_text("two = 2\n", encoding="utf-8")

    assert [path.name for path, _tree in parsed_modules(tmp_path)] == ["first.py", "second.py"]


def test_the_repositorys_own_tree_is_parsed_once() -> None:
    assert parsed_modules(SRC_DIR) is parsed_modules(SRC_DIR)
