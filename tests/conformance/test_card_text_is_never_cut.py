import ast
from pathlib import Path

import teatree
from tests.conformance._src_tree import parsed_file, python_files, relative_modules, walk_nodes

ROOT = Path(teatree.__file__).parent
HOMES = {"core/modelkit/plain_sentence.py", "core/modelkit/question_card.py"}
CARD_FIELDS = {"checked", "why", "blocker", "quoted", "if_unanswered", "title"}
CARD_TEXT_CALLS = {
    "one_sentence",
    "plain_words",
    "with_quote",
    "CardSubject",
    "issue",
    "merge_request",
    "factory",
    "issue_subject",
}
LIMIT_SUFFIXES = ("_CHARS", "_WORDS")


def _name(node: ast.expr) -> str:
    if isinstance(node, ast.Name):
        return node.id
    return node.attr if isinstance(node, ast.Attribute) else ""


def _card_text(tree: ast.Module) -> list[ast.expr]:
    texts: list[ast.expr] = []
    for call in (node for node in walk_nodes(tree) if isinstance(node, ast.Call)):
        called = _name(call.func)
        if called == "QuestionCard":
            texts += [keyword.value for keyword in call.keywords if keyword.arg in CARD_FIELDS]
        elif called in CARD_TEXT_CALLS:
            texts += [*call.args, *(keyword.value for keyword in call.keywords)]
    return texts


def _cuts(text: ast.expr) -> list[ast.Subscript]:
    return [node for node in ast.walk(text) if isinstance(node, ast.Subscript) and isinstance(node.slice, ast.Slice)]


def _is_limit(node: ast.expr | None) -> bool:
    return node is not None and _name(node).endswith(LIMIT_SUFFIXES)


def _producers() -> dict[str, ast.Module]:
    modules = {path.relative_to(ROOT).as_posix(): path for path in python_files(ROOT)}
    trees = {rel: parsed_file(path) for rel, path in modules.items() if rel not in HOMES}
    return {rel: tree for rel, tree in trees.items() if _card_text(tree)}


def test_no_card_producer_slices_the_text_a_card_shows() -> None:
    cut = [
        f"{rel}:{node.lineno}"
        for rel, tree in _producers().items()
        for text in _card_text(tree)
        for node in _cuts(text)
    ]

    assert cut == []


def _own_limit_cuts(rel: str, tree: ast.Module) -> list[str]:
    scopes = [scope for scope in walk_nodes(tree) if isinstance(scope, ast.FunctionDef)]
    return [
        f"{rel}:{node.lineno}"
        for scope in scopes
        for node in ast.walk(scope)
        if isinstance(node, ast.Subscript)
        and isinstance(node.slice, ast.Slice)
        and _is_limit(node.slice.upper)
        and not (isinstance(node.value, ast.Call) and _name(node.value.func) == "hexdigest")
    ]


def test_no_card_producer_cuts_to_a_limit_of_its_own() -> None:
    assert [cut for rel, tree in _producers().items() for cut in _own_limit_cuts(rel, tree)] == []


def test_the_pin_sees_a_cut_quote_and_a_limit_of_its_own() -> None:
    tree = ast.parse("def ask(text):\n    why = text[:_X_CHARS]\n    return QuestionCard(quoted=text[:300], why=why)\n")

    assert [node.lineno for text in _card_text(tree) for node in _cuts(text)] == [3]
    assert _own_limit_cuts("x.py", tree) == ["x.py:2"]


def _ledger_title_cuts(trees: dict[str, ast.Module]) -> list[str]:
    """Slices in a dream gap's title and in the body of each function that builds one: the lesson card quotes it."""
    titles = [
        keyword.value
        for tree in trees.values()
        for call in walk_nodes(tree)
        if isinstance(call, ast.Call) and _name(call.func) == "GapSpec"
        for keyword in call.keywords
        if keyword.arg == "title"
    ]
    builders = {_name(call.func) for title in titles for call in ast.walk(title) if isinstance(call, ast.Call)}
    bodies = [
        (rel, function)
        for rel, tree in trees.items()
        for function in walk_nodes(tree)
        if isinstance(function, ast.FunctionDef) and function.name in builders
    ]
    return [
        *(f"title:{node.lineno}" for title in titles for node in _cuts(title)),
        *(f"{rel}:{node.lineno}" for rel, function in bodies for node in _cuts(function)),
    ]


def test_no_dream_lesson_title_is_cut_on_its_way_to_the_card() -> None:
    trees = relative_modules(ROOT)

    assert _ledger_title_cuts({rel: tree for rel, tree in trees.items() if rel not in HOMES}) == []


def test_the_pin_sees_the_sixty_character_title_that_cut_cards_2267_to_2270() -> None:
    planted = ast.parse(
        "def gap_title(prefix, rule):\n"
        "    return f\"{prefix}: {neutralize_bare_references(rule.strip().split('. ')[0][:60].rstrip())}\"\n"
        "def finding_gap(rule):\n"
        "    return GapSpec(gap_key=rule, title=gap_title('Workflow gap', rule), cluster_key=rule)\n"
    )

    assert _ledger_title_cuts({"umbrella_ledger.py": planted}) == ["umbrella_ledger.py:2"]


def test_every_shortened_text_uses_a_limit_of_the_card_composer() -> None:
    limits = [
        f"{path.relative_to(ROOT).as_posix()}:{call.lineno}"
        for path in python_files(ROOT)
        for call in walk_nodes(parsed_file(path))
        if isinstance(call, ast.Call)
        and _name(call.func) == "shortened"
        and not (len(call.args) > 1 and _name(call.args[1]).startswith("MAX_"))
    ]

    assert limits == []
