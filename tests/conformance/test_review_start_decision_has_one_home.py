"""Whether a person has a colleague's merge request in hand is read where a review starts, and nowhere after.

The pristine check is the start decision; the broadcast scanner asks the same rules early (its Slack claim and
its forge probe, both built on the rules' homes). The approval, the posting of findings and the review reactions
never ask them: a review that started finishes and posts whatever people did meanwhile.
"""

import ast

from tests.conformance._src_tree import every_src_module, walk_nodes

#: Each reader of who has the merge request in hand, with its home and the modules that may call it.
PERSON_RULES = {
    "pristine_skip_reason": ("core/review/pristine.py", {"core/review/pr_open_state.py"}),
    "forge_review_activity": ("core/review/nag_owed.py", {"core/review/pristine.py", "core/review/review_taken.py"}),
    "broadcast_claimed_by_other": (
        "core/review/review_candidate.py",
        {"core/review/pristine.py", "core/review/review_candidate.py", "loop/scanners/slack_broadcast_claims.py"},
    ),
    "review_taken_by_other": ("core/review/review_taken.py", {"loop/scanner_factory_broadcast_claims.py"}),
    "not_claimants": (
        "core/review/review_candidate.py",
        {"core/review/pristine.py", "core/review/review_candidate.py"},
    ),
}
START_MODULES = frozenset({"teatree.core.review.pristine", "teatree.core.review.review_taken"})
#: What runs after a review started: the approval, the findings and the reactions on the request.
AFTER_THE_START = (
    "approvals/owner_reviewer.py",
    "core/review/verdict_findings_publish.py",
    "core/review/nit_lane.py",
    "loop/scanners/review_done_ack.py",
    "loop/review_done_reactions.py",
    "loop/scanners/slack_broadcast_connect.py",
)


def _src() -> dict[str, ast.Module]:
    return {path.removeprefix("teatree/"): tree for path, tree in every_src_module() if path.startswith("teatree/")}


def _names_used(tree: ast.Module) -> set[str]:
    imports = [node for node in walk_nodes(tree) if isinstance(node, ast.ImportFrom)]
    imported = {alias.name for node in imports for alias in node.names} | {str(node.module) for node in imports}
    calls = [node for node in walk_nodes(tree) if isinstance(node, ast.Call)]
    called = {name for node in calls if (name := getattr(node.func, "id", getattr(node.func, "attr", None)))}
    resolved = {
        target.value.rsplit(".", 1)[-1]
        for node in calls
        if getattr(node.func, "id", getattr(node.func, "attr", None)) == "resolve_name"
        for target in node.args[:1]
        if isinstance(target, ast.Constant) and isinstance(target.value, str)
    }
    return imported | called | resolved


def test_each_person_rule_is_defined_once_and_read_only_where_a_review_starts() -> None:
    modules = _src()

    for rule, (home, readers) in PERSON_RULES.items():
        defined = {
            name
            for name, tree in modules.items()
            if any(isinstance(node, ast.FunctionDef) and node.name == rule for node in walk_nodes(tree))
        }
        used = {name for name, tree in modules.items() if name != home and rule in _names_used(tree)}
        assert (rule, defined) == (rule, {home})
        assert (rule, used) == (rule, readers - {home})


def test_nothing_after_the_start_reads_who_has_the_merge_request_in_hand() -> None:
    modules = _src()
    readers = {*PERSON_RULES, *START_MODULES, "started_review_skip_reason"}
    asked_after_the_start = {module: _names_used(modules[module]) & readers for module in AFTER_THE_START}

    assert {module: asked for module, asked in asked_after_the_start.items() if asked} == {}


#: Where a review that goes on at its head is read: the admission's continuation and the live-post token waiver.
CONTINUATION_READERS = {
    "admitted_at": {"core/review/pr_open_state.py", "core/review/started_review.py"},
    "continuing_colleague_review": {"cli/review/authorize.py"},
}
#: The posture gate: an operator's hold decides there, so nothing that goes on past it is read there.
POSTURE_GATE = ("core/on_behalf_gate_recorded.py", "on_behalf_gate.py")


def test_a_continuing_review_is_defined_once_read_where_it_waives_and_never_by_the_posture_gate() -> None:
    modules = _src()
    defined = {
        name
        for name, tree in modules.items()
        for node in walk_nodes(tree)
        if isinstance(node, ast.FunctionDef) and node.name in CONTINUATION_READERS
    }
    readers = {
        rule: {name for name, tree in modules.items() if rule in _names_used(tree)} for rule in CONTINUATION_READERS
    }

    assert defined == {"core/review/started_review.py"}
    assert readers == CONTINUATION_READERS
    assert {gate for gate in POSTURE_GATE if _names_used(modules[gate]) & {*CONTINUATION_READERS}} == set()
