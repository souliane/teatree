# test-path: cross-cutting
"""Fitness function: what a loop anchor row is, how it is queried and how it reads has one home, ``core/forge_url.py``.

The dashboard hides the loops' own anchor rows and labels them from one classifier. A second definition of the
predicate, its SQL twin or the description, or a dashboard module matching an anchor shape itself, would let one
surface hide a row another still lists. Each check carries an anti-vacuity control.
"""

import ast

from teatree.core.forge_url import LoopAnchorScheme
from tests.conformance._src_tree import SRC_DIR, package_modules, walk_nodes

_HOME = "core/forge_url.py"
_SHAPE_HOMES = (_HOME, "utils/url_slug.py")
_ENTRY_POINTS = (
    "is_loop_row_url",
    "is_loop_anchor_url",
    "is_cadence_anchor_url",
    "is_synthetic_ticket_url",
    "synthetic_loop_umbrella_q",
    "loop_anchor_q",
    "loop_anchor_description",
    "directive_impl_anchor",
)
_REGISTERED_SPELLINGS = (*(scheme.url("") for scheme in LoopAnchorScheme), "#directive-impl=")
_ANCHOR_SHAPES = ("STANDING_CONVERSATION_PREFIX", "SYNTHETIC_LOOP_UMBRELLA_URL", "t3.invalid", *_REGISTERED_SPELLINGS)


def _defines(tree: ast.Module, name: str) -> bool:
    return any(
        isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef) and node.name == name for node in walk_nodes(tree)
    )


def _docstrings(tree: ast.AST) -> list[ast.expr]:
    scopes = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    return [
        node.body[0].value
        for node in walk_nodes(tree)
        if isinstance(node, scopes) and node.body and isinstance(node.body[0], ast.Expr)
    ]


def _names_an_anchor_shape(tree: ast.Module, shapes: tuple[str, ...] = _ANCHOR_SHAPES) -> bool:
    docstrings = _docstrings(tree)
    return any(
        (isinstance(node, ast.Name) and node.id in shapes)
        or (isinstance(node, ast.alias) and node.name in shapes)
        or (
            isinstance(node, ast.Constant)
            and isinstance(node.value, str)
            and not any(node is doc for doc in docstrings)
            and any(shape in node.value for shape in shapes)
        )
        for node in walk_nodes(tree)
    )


def _hand_spelled_placeholders(tree: ast.Module) -> list[ast.expr]:
    return [
        keyword.value
        for node in walk_nodes(tree)
        if isinstance(node, ast.Call)
        for keyword in node.keywords
        if keyword.arg == "placeholder_issue_url" and isinstance(keyword.value, ast.JoinedStr | ast.Constant)
    ]


class TestTheClassifierIsDefinedOnce:
    def test_each_entry_point_has_one_definition_in_the_home_module(self) -> None:
        for name in _ENTRY_POINTS:
            homes = [relative for relative, tree in package_modules().items() if _defines(tree, name)]

            assert homes == [_HOME], name

    def test_the_checker_finds_a_definition(self) -> None:
        assert _defines(ast.parse("def loop_anchor_q(field):\n    return field\n"), "loop_anchor_q")


class TestEveryProducerBuildsItsUrlFromTheRegistry:
    def test_no_module_outside_the_homes_spells_a_registered_anchor_shape(self) -> None:
        offenders = [
            relative
            for relative, tree in package_modules().items()
            if relative not in _SHAPE_HOMES and _names_an_anchor_shape(tree, _REGISTERED_SPELLINGS)
        ]

        assert offenders == []

    def test_no_cadence_producer_hand_spells_its_placeholder_url(self) -> None:
        offenders = [relative for relative, tree in package_modules().items() if _hand_spelled_placeholders(tree)]

        assert offenders == []

    def test_the_checkers_flag_a_hand_spelled_producer(self) -> None:
        assert _names_an_anchor_shape(ast.parse('url = f"backlog-sweep://{overlay}"\n'), _REGISTERED_SPELLINGS)
        assert _names_an_anchor_shape(ast.parse('url = f"{umbrella}#directive-impl={pk}"\n'), _REGISTERED_SPELLINGS)
        assert _hand_spelled_placeholders(ast.parse('queue(placeholder_issue_url=f"future-loop://{overlay}")\n'))
        assert not _hand_spelled_placeholders(
            ast.parse("queue(placeholder_issue_url=LoopAnchorScheme.X.url(overlay))\n")
        )


class TestTheDashboardAsksTheHomeModule:
    def test_no_dash_module_matches_an_anchor_shape_itself(self) -> None:
        offenders = [
            relative
            for relative, tree in package_modules().items()
            if relative.startswith("dash/") and _names_an_anchor_shape(tree)
        ]

        assert offenders == []

    def test_the_board_query_applies_the_home_modules_filter(self) -> None:
        assert "loop_anchor_q" in (SRC_DIR / "dash" / "selectors.py").read_text(encoding="utf-8")

    def test_the_checker_flags_a_second_shape_match(self) -> None:
        assert _names_an_anchor_shape(ast.parse("qs.exclude(issue_url__startswith=STANDING_CONVERSATION_PREFIX)\n"))
        assert _names_an_anchor_shape(ast.parse("if url.startswith('https://t3.invalid/x'):\n    pass\n"))
        assert _names_an_anchor_shape(
            ast.parse("from teatree.utils.standing_conversation import STANDING_CONVERSATION_PREFIX\n")
        )
        assert not _names_an_anchor_shape(ast.parse('"""A ``dogfood-smoke://`` key has no link."""\n'))
