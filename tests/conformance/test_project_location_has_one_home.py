"""Only ``utils/url_slug.py`` partitions or splits on the literal ``"/-/"``; a regular expression cutter is not seen."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, parsed_file, python_files

HOME = "utils/url_slug.py"
_CUTS = frozenset({"partition", "rpartition", "split", "rsplit"})


def _cuts_at_the_project_end(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr in _CUTS
        and any(isinstance(arg, ast.Constant) and arg.value == "/-/" for arg in node.args)
    )


def _cutters(root: Path) -> list[str]:
    return sorted(
        path.relative_to(root).as_posix()
        for path in python_files(root)
        if any(_cuts_at_the_project_end(node) for node in ast.walk(parsed_file(path)))
    )


def test_only_the_home_splits_on_the_literal_project_end_marker() -> None:
    assert _cutters(SRC_DIR) == [HOME]


def test_the_pin_sees_a_planted_copy_whichever_way_it_cuts(tmp_path: Path) -> None:
    (tmp_path / "partitioned.py").write_text('path = url.partition("/-/")[0]\n', encoding="utf-8")
    (tmp_path / "split.py").write_text('path = url.split("/-/", 1)[0]\n', encoding="utf-8")
    (tmp_path / "unrelated.py").write_text('path = url.replace("/-/", "/")\n', encoding="utf-8")

    assert _cutters(tmp_path) == ["partitioned.py", "split.py"]
