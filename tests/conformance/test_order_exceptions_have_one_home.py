"""What an admin's recorded order never covers is worded in ``core/models/owner_grant.py`` alone."""

import ast
from pathlib import Path

from teatree.core.models.owner_grant import UNSHIPPED_WORK_RULE
from tests.conformance._src_tree import REPO_ROOT, SRC_DIR, python_files

HOME = "core/models/owner_grant.py"
_ORDER_BRIEFS = ("core/answering/", "agents/", "loop/slack_answer/")
_SPELLINGS = ("exists on no remote", "secret scanning", "history rewrite", "force-push a default")


def _spelled_in(tree: ast.AST) -> bool:
    return any(
        isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and any(spelling in node.value for spelling in _SPELLINGS)
        for node in ast.walk(tree)
    )


def _modules_spelling(root: Path) -> set[str]:
    return {
        relative
        for path in python_files(root)
        if (relative := path.relative_to(root).as_posix()).startswith(_ORDER_BRIEFS)
        and _spelled_in(ast.parse(path.read_text(encoding="utf-8")))
    }


def test_no_brief_that_carries_an_order_spells_its_exceptions_itself() -> None:
    assert _modules_spelling(SRC_DIR) == set()


def test_the_home_holds_the_exceptions() -> None:
    assert _spelled_in(ast.parse((SRC_DIR / HOME).read_text(encoding="utf-8")))


def test_a_second_spelling_is_seen(tmp_path: Path) -> None:
    (tmp_path / "agents").mkdir()
    (tmp_path / "agents" / "brief.py").write_text('STOPS = "never discard work that exists on no remote"\n')

    assert _modules_spelling(tmp_path) == {"agents/brief.py"}


def test_the_unshipped_work_rule_is_rule_1s_corollary_word_for_word() -> None:
    assert f"Corollary: {UNSHIPPED_WORK_RULE}." in (REPO_ROOT / "skills" / "rules" / "RULES.md").read_text(
        encoding="utf-8"
    )
