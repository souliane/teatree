"""How a merge request opens in each repository class is decided in one module that the API hold and the push read."""

import ast
from pathlib import Path

import teatree
from teatree.forge_identity.merge_request_opening import OpeningPush, merge_request_opening
from tests._declared_repos import declaring

_SRC = Path(teatree.__file__).parent
_READERS = ("forge_identity/ladder.py", "forge_identity/lanes.py")
RULED_PRODUCT = "example-group/example-product"


def _names(module: str) -> set[str]:
    tree = ast.parse((_SRC / module).read_text(encoding="utf-8"))
    return {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}


def test_the_api_hold_and_the_push_options_read_the_one_decision() -> None:
    assert all("merge_request_opening" in _names(module) for module in _READERS)
    assert not any("is_product_repository" in _names(module) for module in _READERS)


def test_a_product_repository_opens_by_push_alone_and_another_also_over_the_api() -> None:
    product, other = merge_request_opening(RULED_PRODUCT), merge_request_opening("example-group/another-repo")

    assert (product.by_api, product.by_push) == (False, True)
    assert (other.by_api, other.by_push) == (True, True)


def test_a_repository_whose_class_cannot_be_read_opens_neither_way() -> None:
    with declaring(readable=False):
        unread = merge_request_opening(RULED_PRODUCT)
    nameless = merge_request_opening("")

    assert (unread.by_api, unread.by_push) == (False, False)
    assert (nameless.by_api, nameless.by_push) == (False, False)
    assert unread.opening_push("/no/checkout", "factory/1-ship", RULED_PRODUCT) == OpeningPush()


_LADDER_ENTRIES = frozenset({"resolve", "choose", "_user"})


def _ladder_names(tree: ast.Module) -> set[str]:
    imported = {
        alias.asname or alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom)
        for alias in node.names
        if alias.name in _LADDER_ENTRIES
    }
    return _LADDER_ENTRIES | imported


def _called_name(func: ast.expr) -> str:
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


def _openings_passed() -> set[tuple[str, str]]:
    found: set[tuple[str, str]] = set()
    for path in _SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = _ladder_names(tree)
        for node in ast.walk(tree):
            if isinstance(node, ast.Call) and _called_name(node.func) in names:
                found |= {
                    (path.relative_to(_SRC).as_posix(), ast.unparse(word.value))
                    for word in node.keywords
                    if word.arg == "opening"
                }
    return found


def test_only_the_worker_route_tells_an_edit_from_an_opening_and_reads_it_from_the_write_kind() -> None:
    assert _openings_passed() == {
        ("forge_identity/api.py", "opening"),
        ("forge_identity/ladder.py", "opening"),
        ("forge_identity/routing.py", "request.kind == 'mr_create'"),
        ("forge_identity/explanation.py", "False"),
    }


def test_the_pin_sees_an_aliased_or_attribute_call_that_passes_an_opening() -> None:
    planted = ast.parse(
        "from teatree.forge_identity import resolve as pick\n"
        "pick('a/b', MR_WRITE, opening=True)\n"
        "ladder.choose('a/b', MR_WRITE, opening=False)\n"
    )
    names = _ladder_names(planted)
    calls = [node for node in ast.walk(planted) if isinstance(node, ast.Call) and _called_name(node.func) in names]

    assert len(calls) == 2


def _callers(name: str) -> set[str]:
    found: set[str] = set()
    for path in _SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = (node.func for node in ast.walk(tree) if isinstance(node, ast.Call))
        if any(isinstance(func, ast.Name) and func.id == name for func in names):
            found.add(path.relative_to(_SRC).as_posix())
    return found


def test_the_api_create_and_the_opening_push_read_the_new_merge_request_checks_from_one_home() -> None:
    assert _callers("new_merge_request") == {"core/push/fast_push.py", "forge_identity/merge_request_opening.py"}
    assert _callers("ci_definition_pending") == {"core/push/new_merge_request.py"}


def test_the_api_hold_of_a_class_that_cannot_be_read_names_that_and_promises_no_push() -> None:
    with declaring(readable=False):
        unread = merge_request_opening(RULED_PRODUCT)

    assert "cannot be read" in unread.held_because
    assert "product repository" not in unread.held_because
    assert "push" not in unread.remedy
