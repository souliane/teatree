"""A directive's words reach an owner card only through the home that links them when the card cannot quote them."""

import ast

from tests.conformance._src_tree import SRC_DIR, iter_all_parsed_modules

HOME = SRC_DIR / "core" / "answering" / "directive_words.py"


def quotes_of_directive_words(module: ast.Module) -> list[int]:
    return [
        node.lineno
        for node in ast.walk(module)
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "with_quote"
        and any(
            isinstance(part, ast.Attribute) and part.attr == "raw_text" for arg in node.args for part in ast.walk(arg)
        )
    ]


def test_only_the_home_quotes_a_directive_s_words() -> None:
    elsewhere = {
        str(path.relative_to(SRC_DIR)): lines
        for path, module in iter_all_parsed_modules(SRC_DIR)
        if path != HOME and (lines := quotes_of_directive_words(module))
    }

    assert elsewhere == {}


def test_a_planted_quote_of_a_directive_s_words_is_found() -> None:
    planted = ast.parse("card = card.with_quote(question, directive.raw_text)")

    assert quotes_of_directive_words(planted) == [1]
