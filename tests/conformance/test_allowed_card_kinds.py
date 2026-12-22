"""The closed list of admin card kinds is the one table in ``teatree.types``, and nothing else lists them."""

import ast

from teatree.core.modelkit.owner_decision import ALLOWED_CARD_KINDS, AdminDecision
from teatree.types import AdminCardKind
from tests._factory_owned import instance_sources
from tests.conformance._src_tree import REPO_ROOT, src_modules

_TABLE_HOME = "src/teatree/types.py"
_DECISION_LIST_HOME = "src/teatree/core/modelkit/owner_decision.py"
_MIN_MODULES = 500
_MIN_FACTORY_MODULES = 100


def _relative(path: object) -> str:
    return str(path.relative_to(REPO_ROOT))  # type: ignore[attr-defined]


def test_the_constant_names_every_kind_of_the_table_and_no_other() -> None:
    assert {kind.name for kind in ALLOWED_CARD_KINDS} == {
        "START",
        "MERGE_ASK",
        "DREAM_LESSON",
        "PLANNING",
        "PUBLIC_POST",
        "MONEY_OR_PLAN",
        "IRREVERSIBLE",
        "CREDENTIALS",
        "PRESET_CHANGE",
        "ARCHITECTURE",
        "PRODUCT_SCOPE",
        "STOPPED_TICKET",
    }
    assert len(ALLOWED_CARD_KINDS) == 12


def test_the_constant_is_the_table_and_not_a_copy_of_it() -> None:
    assert frozenset(AdminCardKind) == ALLOWED_CARD_KINDS


def test_no_module_spells_a_kind_marker_outside_the_table() -> None:
    values = {kind.value for kind in AdminCardKind}
    modules = src_modules()
    spelled = sorted(
        f"{_relative(path)}: {node.value}"
        for path, tree in modules
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and node.value in values and _relative(path) != _TABLE_HOME
    )
    assert len(modules) >= _MIN_MODULES
    assert spelled == []


def _core_and_factory_modules() -> list[tuple[object, ast.Module]]:
    """Core's parsed modules and the instance packages' own, which core's scans leave out."""
    instance_modules = [
        (path, ast.parse(path.read_text(encoding="utf-8"), filename=str(path))) for path in instance_sources()
    ]
    assert len(instance_modules) >= _MIN_FACTORY_MODULES
    return [*src_modules(), *instance_modules]


def test_no_module_lists_decisions_as_card_kinds_outside_their_home() -> None:
    lists = sorted(
        f"{_relative(path)}:{node.lineno}"
        for path, tree in _core_and_factory_modules()
        for node in ast.walk(tree)
        if isinstance(node, ast.Tuple | ast.Set | ast.List)
        and sum(
            isinstance(item, ast.Attribute) and ast.unparse(item).startswith("AdminDecision.") for item in node.elts
        )
        >= 2
        and _relative(path) != _DECISION_LIST_HOME
    )
    assert lists == []


def test_every_decision_is_a_kind_of_the_table_until_the_admins_choose_otherwise() -> None:
    assert {AdminCardKind(f"{decision}:") for decision in AdminDecision} <= ALLOWED_CARD_KINDS
