"""The words an admin cannot read on a card have one home: the jargon tuples of ``question_card``."""

import ast
from pathlib import Path

from tests.conformance._src_tree import python_files

SRC = Path(__file__).resolve().parents[2] / "src"
HOME = "teatree/core/modelkit/question_card.py"


def _word_lists(root: Path) -> set[str]:
    return {
        str(path.relative_to(root))
        for path in python_files(root)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Assign)
        and any(getattr(target, "id", "").endswith("JARGON_WORDS") for target in node.targets)
    }


def test_only_the_question_card_lists_the_words_an_admin_cannot_read() -> None:
    assert _word_lists(SRC) == {HOME}


def test_the_scan_sees_a_second_list(tmp_path: Path) -> None:
    (tmp_path / "second.py").write_text('CARD_JARGON_WORDS = ("task",)\n', encoding="utf-8")

    assert _word_lists(tmp_path) == {"second.py"}
