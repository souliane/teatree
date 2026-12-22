"""Every owner card a producer builds is a classed kind of the one table; a kind the server settles is never raised."""

import ast
from pathlib import Path

import pytest

from teatree.core.modelkit.owner_card_classes import AGENT_ENVELOPE_DECISION, OWNER_CARD_KINDS, CardClass, OwnerCardKind
from tests.conformance._src_tree import REPO_ROOT, every_src_module, parsed_file

_PACKAGE = "teatree/"
_SRC = REPO_ROOT / "src"
_MIN_SITES = 40


def _owners(tree: ast.Module) -> dict[ast.AST, ast.FunctionDef | ast.AsyncFunctionDef]:
    return {
        child: function
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
        for child in ast.walk(function)
    }


def _called(node: ast.Call) -> str:
    func = node.func
    return func.id if isinstance(func, ast.Name) else func.attr if isinstance(func, ast.Attribute) else ""


def _records(function: ast.FunctionDef | ast.AsyncFunctionDef | None) -> bool:
    return function is not None and any(
        isinstance(node, ast.Call) and _called(node) == "record" for node in ast.walk(function)
    )


def _decision(call: ast.Call) -> str:
    return next((ast.unparse(keyword.value) for keyword in call.keywords if keyword.arg == "decision"), "")


def _built_cards() -> set[tuple[str, str]]:
    """``(site, decision)`` of each ``QuestionCard(``, and of each envelope card a function records."""
    built = set()
    for name, tree in every_src_module():
        if not name.startswith(_PACKAGE) or "migrations" in name.split("/"):
            continue
        owners = _owners(tree)
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            function = owners.get(node)
            site = f"{name.removeprefix(_PACKAGE)}:{function.name if function else '<module>'}"
            if _called(node) == "QuestionCard":
                built.add((site, _decision(node)))
            elif ast.unparse(node.func) == "QuestionCard.from_envelope" and _records(function):
                built.add((site, AGENT_ENVELOPE_DECISION))
    return built


def _kinds(card_class: CardClass) -> list[OwnerCardKind]:
    return [kind for kind in OWNER_CARD_KINDS if kind.card_class is card_class]


def _test_defined(pinned_by: str) -> bool:
    path, _, name = pinned_by.partition("::")
    file = REPO_ROOT / path
    if not Path(file).is_file() or not name:
        return False
    tree = ast.parse(file.read_text(encoding="utf-8"))
    defined = {node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef | ast.FunctionDef)}
    return name.split("::")[0] in defined


def test_every_card_a_producer_builds_is_a_kind_of_the_table_with_its_decision() -> None:
    built = _built_cards()
    tabled = {(kind.site, kind.decision) for kind in _kinds(CardClass.OWNER_DECIDES)}

    assert len(built) >= _MIN_SITES
    assert built - tabled == set(), "a producer builds an owner card no kind classes: add it to owner_card_classes"
    assert tabled - built == set(), "a classed kind names a site that builds no owner card any more"


def test_every_kind_has_a_class_a_one_line_reason_and_a_unique_name() -> None:
    names = [kind.name for kind in OWNER_CARD_KINDS]

    assert len(names) == len(set(names))
    for kind in OWNER_CARD_KINDS:
        assert isinstance(kind.card_class, CardClass), kind.name
        assert kind.reason.endswith("."), kind.name
        assert "\n" not in kind.reason, kind.name


type _Function = ast.FunctionDef | ast.AsyncFunctionDef
type _Reached = tuple[str, _Function]


def _source(module: str) -> ast.Module | None:
    base = _SRC / Path(*module.split("."))
    for file in (base.with_suffix(".py"), base / "__init__.py"):
        if file.is_file():
            return parsed_file(file)
    return None


def _defined(tree: ast.Module) -> dict[str, ast.stmt]:
    named = (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
    return {node.name: node for node in tree.body if isinstance(node, named)}


def _imported(tree: ast.Module) -> dict[str, str]:
    """Each name a ``from teatree... import`` binds, anywhere in the module, as ``<module>:<name>``."""
    return {
        alias.asname or alias.name: f"{node.module}:{alias.name}"
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and (node.module or "").startswith("teatree")
        for alias in node.names
    }


def _lookup(module: str, name: str) -> tuple[str, ast.stmt | ast.Module] | None:
    """What *name* means in *module*: a definition there, one it imports, or a module it imports."""
    tree = _source(module)
    if tree is None:
        return None
    if (found := _defined(tree).get(name)) is not None:
        return module, found
    target = _imported(tree).get(name)
    if target is None:
        return None
    origin, _, attribute = target.partition(":")
    if (submodule := _source(f"{origin}.{attribute}")) is not None:
        return f"{origin}.{attribute}", submodule
    return _lookup(origin, attribute) if origin != module else None


def _member(found: tuple[str, ast.stmt | ast.Module] | None, name: str) -> _Reached | None:
    """*name* read through *found*: a function of a module it names, or a method of a class it names."""
    if found is None:
        return None
    module, node = found
    if isinstance(node, ast.Module):
        return _as_function(_lookup(module, name))
    if isinstance(node, ast.ClassDef):
        return _as_function((module, next((n for n in node.body if getattr(n, "name", "") == name), node)))
    return None


def _as_function(found: tuple[str, ast.AST] | None) -> _Reached | None:
    if found is None or not isinstance(found[1], ast.FunctionDef | ast.AsyncFunctionDef):
        return None
    return found[0], found[1]


def _callees(module: str, function: _Function) -> list[_Reached]:
    reached = []
    for node in ast.walk(function):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            found = _as_function(_lookup(module, func.id))
        elif isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name):
            found = _member(_lookup(module, func.value.id), func.attr)
        else:
            found = None
        if found is not None:
            reached.append(found)
    return reached


def _entry_points(settled_by: str) -> list[_Reached]:
    """The functions a settle path names: a function, a class's method, or each function a module table lists."""
    source, _, path = settled_by.partition(":")
    file = _SRC / _PACKAGE / source
    assert file.is_file(), settled_by
    module = ".".join(file.relative_to(_SRC).with_suffix("").parts)
    tree = parsed_file(file)
    first, _, method = path.partition(".")
    if (found := _defined(tree).get(first)) is not None:
        reached = _member((module, found), method) if method else _as_function((module, found))
        return [reached] if reached is not None else []
    tables = (
        node.value
        for node in tree.body
        if isinstance(node, ast.Assign | ast.AnnAssign) and first in {ast.unparse(t) for t in _targets(node)}
    )
    return [
        found
        for table in tables
        if isinstance(table, ast.Dict)
        for value in table.values
        if isinstance(value, ast.Name) and (found := _as_function(_lookup(module, value.id))) is not None
    ]


def _targets(node: ast.Assign | ast.AnnAssign) -> list[ast.expr]:
    return list(node.targets) if isinstance(node, ast.Assign) else [node.target]


def _produces_a_card(node: ast.AST) -> bool:
    """A call that builds or raises a card: ``QuestionCard(``, ``raise_card(`` or ``DeferredQuestion.record(``."""
    return isinstance(node, ast.Call) and (
        _called(node) in {"QuestionCard", "raise_card"} or ast.unparse(node.func) == "DeferredQuestion.record"
    )


def _cards_reachable(entries: list[_Reached], *, planted: dict[str, _Function] | None = None) -> list[str]:
    """Each function holding a card producer that a call chain from *entries* reaches, as ``<module>:<function>``."""
    planted = planted or {}
    seen: set[tuple[str, str, int]] = set()
    cards: list[str] = []
    pending = list(entries)
    while pending:
        module, function = pending.pop()
        function = planted.get(f"{module}:{function.name}", function)
        if (key := (module, function.name, function.lineno)) in seen:
            continue
        seen.add(key)
        if any(_produces_a_card(node) for node in ast.walk(function)):
            cards.append(f"{module}:{function.name}")
        pending.extend(_callees(module, function))
    return cards


def test_no_card_is_reachable_from_the_path_that_settles_a_server_kind() -> None:
    settled = _kinds(CardClass.SERVER_SETTLES)

    assert settled
    for kind in settled:
        entries = _entry_points(kind.settled_by)
        assert entries, f"{kind.name}: {kind.settled_by} names no function"
        assert _cards_reachable(entries) == [], f"{kind.name}: a card is reachable from {kind.settled_by}"
        assert _test_defined(kind.pinned_by), kind.pinned_by


@pytest.mark.parametrize(
    "producer",
    [
        "QuestionCard(decision=AdminDecision.ARCHITECTURE)",
        "raise_card(request)",
        "DeferredQuestion.record('May I push it?', card=card)",
    ],
)
def test_a_card_planted_in_a_settle_path_is_found(producer: str) -> None:
    kind = next(kind for kind in _kinds(CardClass.SERVER_SETTLES) if kind.name == "a merge a person made on the forge")
    [(module, settle)] = _entry_points(kind.settled_by)
    planted = ast.parse(ast.unparse(settle))
    function = planted.body[0]
    assert isinstance(function, ast.FunctionDef)
    function.body.insert(0, ast.parse(producer).body[0])

    assert _cards_reachable([(module, settle)], planted={f"{module}:{settle.name}": function}) == [
        f"{module}:{settle.name}"
    ]
