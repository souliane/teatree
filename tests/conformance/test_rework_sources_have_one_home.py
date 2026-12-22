"""The states a ticket can be sent back to work from are declared on the ``rework`` transition and derived elsewhere."""

import ast

from teatree.core.models import Ticket
from tests.conformance._src_tree import SRC_DIR, src_modules

_DECLARATION = "core/models/ticket.py"
_REWORK_SOURCES = {"CODED", "TESTED", "SELF_REVIEWED"}


def _lists_the_rework_sources(tree: ast.Module) -> bool:
    literals = (node for node in ast.walk(tree) if isinstance(node, ast.Tuple | ast.List | ast.Set))
    return any(
        {item.attr for item in literal.elts if isinstance(item, ast.Attribute)} == _REWORK_SOURCES
        and len(literal.elts) == len(_REWORK_SOURCES)
        for literal in literals
    )


def test_only_the_transition_declaration_lists_the_states() -> None:
    sites = sorted(
        path.relative_to(SRC_DIR).as_posix() for path, tree in src_modules() if _lists_the_rework_sources(tree)
    )

    assert sites == [_DECLARATION]


def test_the_derived_set_is_the_declared_one() -> None:
    assert Ticket.rework_source_states() == {Ticket.State.CODED, Ticket.State.TESTED, Ticket.State.SELF_REVIEWED}


def test_a_planted_copy_is_seen() -> None:
    assert _lists_the_rework_sources(ast.parse("X = (State.CODED, State.TESTED, State.SELF_REVIEWED)"))
    assert not _lists_the_rework_sources(ast.parse("X = (State.CODED, State.TESTED)"))
