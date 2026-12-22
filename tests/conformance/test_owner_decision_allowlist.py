"""Only a pinned set of call sites may turn a question into an owner DM.

``DeferredQuestion.record`` is deny-by-default: a row is internal unless the caller passes a
``QuestionCard``, whose ``decision`` names the kind. Each call site that passes one is listed here, and each
place a card is built is a classed kind of ``owner_card_classes`` (``test_every_owner_card_has_a_class``), so a
new owner question is a reviewed edit, never a side effect of one more ``record(...)``.
"""

import ast
from pathlib import Path

from teatree.core.modelkit.owner_decision import ADMIN_RAISABLE_DECISIONS
from tests.conformance._src_tree import REPO_ROOT, parsed_modules, src_modules, walk_nodes

_ESCALATION_CARD_KINDS = frozenset(
    {"CREDENTIALS", "MONEY_OR_PLAN", "PUBLIC_POST", "IRREVERSIBLE", "ARCHITECTURE", "PRODUCT_SCOPE"}
)

_OWNER_RECORD_SITES: frozenset[tuple[str, str]] = frozenset(
    {
        ("src/teatree/agents/reactive_envelope_recorders.py", "_maybe_record_answer_draft"),
        ("src/teatree/agents/reactive_envelope_recorders.py", "_maybe_record_escalation_card"),
        ("src/teatree/core/answering/escalation.py", "_raise_unserved"),
        ("src/teatree/core/escalation/raise_card.py", "raise_held_card"),
        ("src/teatree/core/gates/directive_interpret_gate.py", "_record_clarifications"),
        ("src/teatree/core/gates/gate_escape_request.py", "request_owner_escape"),
        ("src/teatree/core/gates/merge_item_waiver.py", "request_merge_item_waiver"),
        ("src/teatree/core/issue_writes/held_description.py", "hold_description"),
        ("src/teatree/core/asking/ladder.py", "ask"),
        ("src/teatree/loops/dream/lesson_digest.py", "_record"),
        ("src/teatree/core/management/commands/recipe.py", "_queue_recipe_approval"),
        ("src/teatree/core/factory/parked_ticket_decision.py", "ask_owner_about_parked"),
        ("src/teatree/core/merge/void_request.py", "request_void"),
        ("src/teatree/core/review/owner_waits.py", "ask_owner_to_approve_post"),
        ("src/teatree/core/models/task_handoff.py", "record_deferred_question"),
        ("src/teatree/core/review/mr_state_question.py", "ask_mr_state"),
        ("src/teatree/core/worktree/survivor_notice.py", "page_surviving_checkout"),
        ("src/teatree/core/worktree/unshipped_work.py", "escalate_unshipped_work_once"),
        ("src/teatree/loop/scanners/inert_gate_questions.py", "scan"),
        ("src/teatree/loop/scanners/override_lift.py", "raise_override_lift_questions"),
        ("src/teatree/loop/scanners/triage_cards.py", "_record"),
        ("src/teatree/loop/own_mr_fix_rounds.py", "_post_bound_card"),
        ("src/teatree/core/asking/standing_question.py", "ask_always_or_once"),
    }
)

#: The one ``ask_mr_state`` caller asking the owner (the review request sender calls it); every other is the factory's.
_OWNER_MR_STATE_ASKERS = frozenset({"src/teatree/core/review/mr_state_question.py"})

#: Fewer calls than these means the walk stopped seeing them, not that they went away.
_MIN_RECORD_CALLS = 30
_MIN_MR_STATE_ASKS = 4


def _calls(name: str) -> list[tuple[str, str, ast.Call]]:
    modules = (*src_modules(), *parsed_modules(REPO_ROOT / "hooks"))
    return [call for path, tree in modules for call in _calls_in(path, tree, name)]


def _calls_in(path: Path, tree: ast.Module, name: str) -> list[tuple[str, str, ast.Call]]:
    owner = {
        child: function.name
        for function in walk_nodes(tree)
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
        for child in ast.walk(function)
    }
    return [
        (str(path.relative_to(REPO_ROOT)), owner.get(node, "<module>"), node)
        for node in walk_nodes(tree)
        if isinstance(node, ast.Call) and _is_call_to(node, name)
    ]


def _is_call_to(call: ast.Call, name: str) -> bool:
    func = call.func
    if isinstance(func, ast.Name):
        return func.id == name
    if not isinstance(func, ast.Attribute):
        return False
    return func.attr == name and (name != "record" or ast.unparse(func.value).endswith("DeferredQuestion"))


def test_the_walk_sees_every_question_producer() -> None:
    assert len(_calls("record")) >= _MIN_RECORD_CALLS
    assert len(_calls("ask_mr_state")) >= _MIN_MR_STATE_ASKS


def test_no_call_site_sets_the_audience_directly() -> None:
    offenders = [
        (path, function)
        for path, function, call in _calls("record")
        if any(keyword.arg == "audience" for keyword in call.keywords)
    ]
    assert offenders == []


def test_no_call_site_names_a_decision_outside_a_card() -> None:
    offenders = [
        (path, function)
        for path, function, call in _calls("record")
        if any(keyword.arg in {"decision", "checked"} for keyword in call.keywords)
    ]
    assert offenders == []


def test_only_the_pinned_call_sites_record_an_owner_card() -> None:
    owner_sites = {
        (path, function) for path, function, call in _calls("record") if any(kw.arg == "card" for kw in call.keywords)
    }
    assert owner_sites == _OWNER_RECORD_SITES


def test_the_escalation_card_names_exactly_the_kinds_the_owner_may_be_asked_about() -> None:
    assert {decision.name for decision in ADMIN_RAISABLE_DECISIONS} == _ESCALATION_CARD_KINDS


def test_only_the_review_request_sender_asks_the_owner_about_a_merge_request() -> None:
    askers = {
        path for path, _function, call in _calls("ask_mr_state") if any(kw.arg == "owner" for kw in call.keywords)
    }
    assert askers == _OWNER_MR_STATE_ASKERS
