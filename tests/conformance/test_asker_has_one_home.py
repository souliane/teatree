"""Who is asking is decided in ``loop/owner_identity.py`` only: routing never compares a sender with an owner id."""

import ast
from pathlib import Path

from tests.conformance._src_tree import SRC_DIR, src_modules

OWNER_COMPARISONS = frozenset({"is_the_owner", "sent_by_owner", "sent_by_operator", "configured_owner_id"})

ROUTING_MODULES = (
    "loop/slack_answer/coordinator_route.py",
    "loop/slack_answer/cycle.py",
    "loop/slack_answer/foreign_operator.py",
    "loop/scanners/slack_dm_recorder.py",
    "loops/slack_inbound.py",
)

OWNER_ONLY_MODULES = frozenset(
    {
        "loop/owner_identity.py",
        "loop/owner_grant_recorder.py",
        "loop/question_binding.py",
        "loop/question_click.py",
        "loop/slack_answer/card_discussion.py",
        "loop/slack_answer/priority_directive.py",
        "loop/scanners/owner_dm_rows.py",
        "loop/scanners/red_card.py",
        "loops/slack_catchup_job.py",
    }
)


def _names_an_owner_comparison(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id in OWNER_COMPARISONS
    if isinstance(node, ast.Attribute):
        return node.attr in OWNER_COMPARISONS
    return isinstance(node, ast.alias) and node.name in OWNER_COMPARISONS


def _owner_comparisons(tree: ast.AST) -> list[int]:
    return [node.lineno for node in ast.walk(tree) if _names_an_owner_comparison(node)]


def test_the_routing_modules_never_compare_a_sender_with_an_owner_id() -> None:
    found = {
        module: lines
        for module in ROUTING_MODULES
        if (lines := _owner_comparisons(ast.parse((SRC_DIR / module).read_text(encoding="utf-8"))))
    }

    assert found == {}


def test_only_the_named_owner_only_modules_compare_a_sender_with_an_owner_id() -> None:
    found = {
        str(path.relative_to(SRC_DIR))
        for path, tree in src_modules()
        if _owner_comparisons(tree) and str(path.relative_to(SRC_DIR)) not in OWNER_ONLY_MODULES
    }

    assert found == set()


def test_every_routing_module_and_owner_only_module_exists() -> None:
    missing = [module for module in (*ROUTING_MODULES, *OWNER_ONLY_MODULES) if not (SRC_DIR / module).is_file()]

    assert missing == []


def test_the_scan_sees_a_direct_comparison_in_any_spelling(tmp_path: Path) -> None:
    planted = tmp_path / "planted.py"
    planted.write_text(
        "from teatree.loop.owner_identity import is_the_owner\n"
        "def f(unit, owner):\n    return is_the_owner(unit.user, owner)\n"
        "def g(identity, unit, owner):\n    return identity.configured_owner_id(unit)\n",
        encoding="utf-8",
    )

    assert _owner_comparisons(ast.parse(planted.read_text(encoding="utf-8"))) != []


def test_a_module_that_asks_the_one_home_is_clean(tmp_path: Path) -> None:
    clean = tmp_path / "clean.py"
    clean.write_text(
        "from teatree.loop.owner_identity import AskerLevel, asker_level\n"
        "def f(user, backend):\n    return asker_level(user, backend) is AskerLevel.ADMIN\n",
        encoding="utf-8",
    )

    assert _owner_comparisons(ast.parse(clean.read_text(encoding="utf-8"))) == []
