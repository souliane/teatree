"""The relevance rule has one accessor shared by the claim and the mint, and a cancel has one writer."""

import ast

from tests.conformance._src_tree import SRC_DIR, src_modules

_RULE = "irrelevance_reason"
_ACCESSOR = "irrelevance_of"

_RULE_SITES: dict[str, str] = {
    "core/factory/task_relevance.py": "the rule itself",
    "core/model_registries.py": "registers the rule as the resolver the models read",
    "core/models/plan_decision.py": "the one accessor: the claim refusal and the mint's creation guard both call it",
    "core/factory/task_retirement.py": "the retirement sweep records the rule's reason on the row it retires",
    "core/management/commands/_tasks_retire_commands.py": "the operator's retire verb prints the rule's reason",
}
_ACCESSOR_SITES = {"core/models/plan_decision.py", "core/models/task_claim.py", "core/factory/phase_task_mint.py"}
_CANCEL_RECORD_KEYS = ("cancel_source", "cancel_kind", "cancel_reason")
_CANCEL_RECORD_SITES: dict[str, str] = {
    "core/models/task_cancel_source.py": "the one writer of a cancel and the reads of its record",
}


def names(tree: ast.Module, wanted: str) -> bool:
    return any(
        (isinstance(node, ast.Name) and node.id == wanted)
        or (isinstance(node, ast.Attribute) and node.attr == wanted)
        or (isinstance(node, ast.alias) and node.name == wanted)
        or (isinstance(node, ast.FunctionDef) and node.name == wanted)
        or (isinstance(node, ast.Constant) and node.value == wanted)
        for node in ast.walk(tree)
    )


def spells(tree: ast.Module, wanted: str) -> bool:
    return any(isinstance(node, ast.Constant) and node.value == wanted for node in ast.walk(tree))


def _sites(wanted: str) -> set[str]:
    return {path.relative_to(SRC_DIR).as_posix() for path, tree in src_modules() if names(tree, wanted)}


class TestOneAdmissionGuard:
    def test_the_rule_is_read_only_from_its_listed_sites(self) -> None:
        assert _sites(_RULE) == set(_RULE_SITES)

    def test_the_mint_and_the_claim_share_the_one_accessor(self) -> None:
        assert _sites(_ACCESSOR) == _ACCESSOR_SITES


class TestOneCancelWriter:
    def test_the_cancel_record_is_spelled_only_in_its_home(self) -> None:
        sites = {
            path.relative_to(SRC_DIR).as_posix()
            for path, tree in src_modules()
            if any(spells(tree, key) for key in _CANCEL_RECORD_KEYS)
        }

        assert sites == set(_CANCEL_RECORD_SITES)


class TestTheWalkFiresRed:
    def test_a_planted_call_and_a_planted_resolver_name_are_seen(self) -> None:
        assert names(ast.parse("reason = irrelevance_reason(task)"), _RULE)
        assert names(ast.parse('get_resolver("irrelevance_reason")(task)'), _RULE)
        assert not names(ast.parse("reason = state_irrelevance_reason(task)"), _RULE)

    def test_a_planted_cancel_record_is_seen_and_a_read_of_it_is_not(self) -> None:
        assert spells(ast.parse('result = {"cancel_source": "owner"}'), "cancel_source")
        assert not spells(ast.parse("who = cancel_source(task)"), "cancel_source")
