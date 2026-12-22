"""Every card that asks to start or carry on a ticket's work shows the one check before asking, from its one home."""

import ast

from tests.conformance._src_tree import REPO_ROOT, every_src_module, parsed_file

SRC = REPO_ROOT / "src"
HOME = "teatree/core/intake/ticket_assessment.py"
FACTS_HOME = "teatree/core/intake/ticket_assessment_facts.py"
DELIVERY_HOME = "teatree/core/intake/default_branch_delivery.py"
#: Each producer of such a card, and the function in it that reads the check before the card is raised.
PRODUCERS = {
    "teatree/core/intake/ticket_start_approval.py": "_checked",
    "teatree/started_tickets/ladder.py": "ask",
    "teatree/started_tickets/cards.py": "refresh_card",
    "teatree/core/factory/parked_ticket_decision.py": "_checked",
    "teatree/core/intake/ticket_wanted_park.py": "_ask_admin",
}
#: What builds such a card from a check its callers read; it raises no card of its own accord.
BUILDERS = {"teatree/started_tickets/asks.py"}
#: Raise such a card about no ticket's wanted work, each with why the check does not apply.
EXCLUDED = {
    "teatree/ticket_intake/intake_start_gate.py": "asks again about an issue that has no ticket yet",
    "teatree/started_tickets/owed_merge_request.py": "retries opening a merge request for work already pushed",
}
#: The names that build the marker of a start, stop, parked or not-wanted card.
MARKERS = {
    "StartCard",
    "START_TICKET_CARD",
    "ask_marker",
    "ASK_PREFIX",
    "parked_marker",
    "PARKED_MARKER_PREFIX",
    "TICKET_NOT_WANTED_CARD",
    "START_PREFIX",
}
#: The calls that raise a card, and the keyword that carries its marker.
RAISERS = {"ask": "marker", "record": "dedupe_marker", "EscalationFacts": "dedupe_marker"}
HOME_ENTRIES = {"assessment_before_asking", "stored_assessment"}


def _tree(name: str) -> ast.Module:
    return parsed_file(SRC / name)


def _modules() -> list[tuple[str, ast.Module]]:
    return [(name, tree) for name, tree in every_src_module() if "migrations" not in name.split("/")]


def _called(node: ast.AST) -> set[str]:
    names = set()
    for call in ast.walk(node):
        if isinstance(call, ast.Call):
            func = call.func
            names.add(func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", ""))
    return names


def _named(node: ast.AST) -> set[str]:
    return {
        part.attr if isinstance(part, ast.Attribute) else part.id
        for part in ast.walk(node)
        if isinstance(part, ast.Attribute | ast.Name)
    }


def test_each_producer_reads_the_check_before_it_raises_its_card() -> None:
    missing = []
    for name, function in PRODUCERS.items():
        found = [node for node in ast.walk(_tree(name)) if isinstance(node, ast.FunctionDef) and node.name == function]
        if not found or not _called(found[0]) & HOME_ENTRIES:
            missing.append(f"{name}:{function}")
    assert not missing, f"a card asks about a ticket's work without the check before asking: {missing}"


def test_assessment_and_revalidation_share_one_default_branch_coverage_check() -> None:
    delivery = {node.name: node for node in _tree(DELIVERY_HOME).body if isinstance(node, ast.FunctionDef)}
    facts = {node.name: node for node in ast.walk(_tree(FACTS_HOME)) if isinstance(node, ast.FunctionDef)}
    assert "uncovered" in _called(delivery["verified_default_heads"])
    assert "uncovered" not in _called(_tree(FACTS_HOME))
    assert {"verified_default_heads", "issue"} <= _called(facts["read_facts"])
    readers = {
        f"{name}:{node.name}"
        for name, tree in _modules()
        for node in tree.body
        if isinstance(node, ast.FunctionDef | ast.ClassDef) and "verified_default_heads" in _called(node)
    }
    assert readers == {f"{DELIVERY_HOME}:delivered_on_default_branch", f"{FACTS_HOME}:read_facts"}, (
        "a second wrapper decides default-branch delivery beside its one home"
    )


def test_merge_settlement_paths_share_the_link_requirement() -> None:
    paths = (
        "teatree/core/merge/partial_merge.py",
        "teatree/core/merge/clear_backfill.py",
        "teatree/loop/scanners/board_reconcile_partial_merge.py",
        "teatree/started_tickets/delivery.py",
    )
    for path in paths:
        assert "settlement_refusal" in _called(_tree(path)), path


def _raises_such_a_card(tree: ast.Module) -> bool:
    helpers = {node.name for node in tree.body if isinstance(node, ast.FunctionDef) and _named(node) & MARKERS}
    for call in ast.walk(tree):
        if not isinstance(call, ast.Call):
            continue
        func = call.func
        keyword = RAISERS.get(func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", ""))
        marker = next((item.value for item in call.keywords if item.arg == keyword), None)
        if marker is not None and _named(marker) & (MARKERS | helpers):
            return True
    return False


def test_no_other_module_raises_a_start_stop_parked_or_not_wanted_card() -> None:
    raising = {name for name, tree in _modules() if _raises_such_a_card(tree)}
    unknown = raising - set(PRODUCERS) - BUILDERS - set(EXCLUDED)
    assert not unknown, (
        f"a new producer of a card about a ticket's work skips the check before asking: {sorted(unknown)}"
    )


def test_the_card_builder_is_called_only_by_producers_that_read_the_check() -> None:
    callers = {name for name, tree in _modules() if "record_evidenced_ask" in _called(tree)}
    assert callers <= set(PRODUCERS) | BUILDERS, f"the stop card is built without the check: {sorted(callers)}"


def test_the_check_its_facts_and_its_fence_each_have_one_definition() -> None:
    defined: dict[str, list[str]] = {}
    for name, tree in _modules():
        if any(
            isinstance(node, ast.ImportFrom) and node.module == "teatree.core.intake.ticket_assessment_facts"
            for node in tree.body
        ):
            assert "in_flight" not in _called(tree), f"{name} selects its own peers for an assessment"
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef) and node.name in {
                "assessment_before_asking",
                "claim_confirmed",
                "completion_proof",
                "assessment_facts",
                "in_flight_ticket_facts",
                "fenced_facts",
                "facts_key",
            }:
                defined.setdefault(node.name, []).append(name)
    assert defined == {
        "assessment_before_asking": [HOME],
        "claim_confirmed": [HOME],
        "completion_proof": [HOME],
        "assessment_facts": [FACTS_HOME],
        "in_flight_ticket_facts": [FACTS_HOME],
        "fenced_facts": [FACTS_HOME],
        "facts_key": [FACTS_HOME],
    }


def test_every_excluded_module_still_raises_such_a_card() -> None:
    raising = {name for name, tree in _modules() if _raises_such_a_card(tree)}
    assert set(EXCLUDED) <= raising, f"an exclusion names a module that raises no such card: {set(EXCLUDED) - raising}"


#: Each place work goes on with no card, and the check it runs first.
SILENT_RESUMES = {
    "teatree/started_tickets/cards.py": ("take_over_card", {"carry_on"}),
    "teatree/loop/stuck_ticket_redispatch.py": ("_redispatch_one", {"carry_on"}),
    "teatree/core/tasks.py": ("execute_provision", {"check_need", "park_if_not_wanted"}),
    "teatree/core/intake/need_check_head.py": ("check_need", {"decide_before_start"}),
}


def test_work_that_goes_on_with_no_card_runs_the_check_first() -> None:
    missing = []
    for name, (function, checks) in SILENT_RESUMES.items():
        found = [node for node in ast.walk(_tree(name)) if isinstance(node, ast.FunctionDef) and node.name == function]
        if not found or not checks <= _called(found[0]):
            missing.append(f"{name}:{function}")
    assert not missing, f"work goes on without the check before carrying on: {missing}"


def test_both_verdict_writers_record_the_checked_proof() -> None:
    for module, function in [(HOME, "record_returned"), ("teatree/agents/ticket_wanted.py", "decide")]:
        entry = next(node for node in _tree(module).body if isinstance(node, ast.FunctionDef) and node.name == function)
        assert "record_checked_verdict" in _called(entry)
        assert "record_verdict" not in _called(entry)


def test_all_readers_share_the_target_aware_closing_relation() -> None:
    for module in [
        "teatree/backends/github/issue_relations.py",
        "teatree/loop/scanners/forge_readback.py",
        "teatree/core/merge/partial_merge.py",
    ]:
        assert any(
            isinstance(node, ast.ImportFrom)
            and node.module == "teatree.utils.close_keywords"
            and any(name.name == "closes_issue_url" for name in node.names)
            for node in _tree(module).body
        )
        assert "closes_issue_url" in _called(_tree(module))


def test_both_assessor_briefs_give_the_same_rule_for_mention_only_merges() -> None:
    for module in ["teatree/agents/ticket_wanted.py", "teatree/agents/ticket_assessing_phase_block.py"]:
        assert "COMPLETION_INSTRUCTIONS" in _named(_tree(module))
