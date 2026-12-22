import ast
from pathlib import Path

import teatree
from tests.conformance._src_tree import python_files

_HOME = "core/modelkit/plain_sentence.py"
_NAMES = {"in_pieces", "one_sentence", "plain_words", "shortened"}


def test_the_plain_sentence_helpers_are_defined_in_one_module() -> None:
    root = Path(teatree.__file__).parent
    homes = {
        (path.relative_to(root).as_posix(), node.name)
        for path in python_files(root)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.FunctionDef) and node.name in _NAMES
    }

    assert homes == {(_HOME, name) for name in _NAMES}
