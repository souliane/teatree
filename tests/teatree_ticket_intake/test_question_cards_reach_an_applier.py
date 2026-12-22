"""Every card a producer raises has a reader: a registered applier or reader, the task it parks, or the gate it holds.

A producer records a card (``DeferredQuestion.record(..., card=...)``), asks the ladder for one, or asks
``raise_card``, whose composed card the escalation recorder records. Each producer is classed exactly once, so a
new one fails here until its answer has a reader, including cards built from runtime values.
"""

import ast
import inspect
from collections.abc import Callable
from dataclasses import dataclass
from functools import cache
from importlib import import_module
from pathlib import Path
from types import ModuleType

from teatree.box_probe import critical_workflows
from teatree.core.answering.appliers import ReadElsewhere, registered_appliers, registered_readers
from teatree.core.answering.coordinator_actions import WORK_REQUEST_MARKER
from teatree.core.answering.standing_order import PARKED_MARKER_PREFIX
from teatree.core.asking.decision_markers import COORDINATOR_RUN, REFUSAL_MARKER_PREFIX, decision_prefix
from teatree.core.factory.recipe_approval import RECIPE_APPROVAL_PREFIX
from teatree.core.models import PendingArticleSuggestion
from teatree.core.models.question_subject import HELD_SET_MARKER_PREFIX
from teatree.core.review import owner_waits
from teatree.core.review.mr_state_question import MR_STATE_PREFIX
from teatree.core.worktree import stuck_pr_notice
from teatree.core.worktree.unshipped_work import UNSHIPPED_WORK_PREFIX
from teatree.loop import own_mr_fix_rounds
from teatree.loop.scanners import inert_gate_questions, triage_cards
from teatree.merge_critic import critic_refusals, critic_rounds
from teatree.merge_gates import merge_request_review_head, renovate_fix
from teatree.owner_asks import cards, filing_cards
from teatree.smoke import smoke_followup, smoke_short_tier
from teatree.started_tickets import asks, ci_definition, push_asks
from teatree.ticket_intake import intake_start_gate
from teatree.types import OVERRIDE_LIFT_CARD, START_TICKET_CARD, TICKET_NOT_WANTED_CARD, AdminCardKind
from teatree.user_secrets import claude_relogin

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_LADDER = "teatree.core.asking.ladder"
_ROW_FACTS = frozenset({"parked_task", "task_session"})
_MARKER_KEYWORDS = frozenset({"dedupe_marker", "marker"})

type _Site = tuple[str, str]

#: Sites that only pass on a card a caller or a held task asked for; that caller is the producer classed here.
_PASS_THROUGH: frozenset[_Site] = frozenset(
    {
        ("core/asking/ladder.py", "ask"),
        ("agents/reactive_envelope_recorders.py", "_maybe_record_escalation_card"),
        ("core/escalation/raise_card.py", "raise_held_card"),
    }
)
#: Producers whose card kind a registered applier applies when the answer is given.
_APPLIED: dict[_Site, str] = {
    ("core/answering/news_candidate_card.py", "record_decision"): PendingArticleSuggestion.CARD_PREFIX,
    ("agents/coordinator_capabilities.py", "ask_about_danger"): decision_prefix(COORDINATOR_RUN),
    ("box_probe/critical_workflows.py", "_ask_the_admins"): critical_workflows.CARD_PREFIX,
    ("core/answering/coordinator_actions.py", "_request_work"): WORK_REQUEST_MARKER,
    ("core/worktree/unshipped_work.py", "escalate_unshipped_work_once"): UNSHIPPED_WORK_PREFIX,
    ("loop/scanners/inert_gate_questions.py", "scan"): inert_gate_questions.MARKER_PREFIX,
    ("merge_gates/merge_request_review_head.py", "_ask_owner_once"): merge_request_review_head.QUESTION_MARKER,
    ("ops/models/intake_refusal_notice.py", "record_card"): REFUSAL_MARKER_PREFIX,
    ("core/intake/ticket_start_approval.py", "_record_start_card"): START_TICKET_CARD,
    ("core/intake/ticket_wanted_park.py", "_ask_admin"): TICKET_NOT_WANTED_CARD,
    ("core/review/mr_state_question.py", "ask_mr_state"): MR_STATE_PREFIX,
    ("loop/own_mr_fix_rounds.py", "_post_bound_card"): own_mr_fix_rounds.CARD_PREFIX,
    ("loop/scanners/override_lift.py", "raise_override_lift_questions"): OVERRIDE_LIFT_CARD,
    ("loops/dream/lesson_digest.py", "_record"): AdminCardKind.DREAM_LESSON,
    ("merge_gates/merge_ask.py", "apply_answer"): AdminCardKind.MERGE_ASK,
    ("merge_gates/renovate_fix.py", "_ask_at_the_bound"): renovate_fix.CARD_PREFIX,
    ("owner_asks/cards.py", "record"): cards.MARKER_PREFIX,
    ("owner_asks/filing_cards.py", "ask_before_filing"): filing_cards.FILING_MARKER_PREFIX,
    ("smoke/smoke_followup.py", "_card"): smoke_followup.CARD_PREFIX,
    ("smoke/smoke_short_tier.py", "_admin_question"): smoke_short_tier.CARD_PREFIX,
    ("started_tickets/ci_definition.py", "_ask"): ci_definition.CI_PREFIX,
    ("started_tickets/push_asks.py", "record_gate_abort"): push_asks.GATES_PREFIX,
    ("ticket_intake/intake_start_gate.py", "_record_card"): intake_start_gate.START_PREFIX,
}
#: Producers whose card kind is registered as read when the work it gates runs again.
_READ_ELSEWHERE: dict[_Site, str] = {
    ("core/management/commands/recipe.py", "_queue_recipe_approval"): RECIPE_APPROVAL_PREFIX,
    ("core/review/owner_waits.py", "ask_owner_to_approve_post"): owner_waits.LIVE_POST_MARKER_PREFIX,
    ("core/factory/held_review_card.py", "ask_about_overdue_holds"): HELD_SET_MARKER_PREFIX,
    ("core/factory/parked_ticket_decision.py", "ask_owner_about_parked"): PARKED_MARKER_PREFIX,
    ("core/worktree/stuck_pr_notice.py", "ask_owner_about_stuck_pr"): stuck_pr_notice.MARKER_PREFIX,
    ("loop/scanners/triage_cards.py", "_record"): triage_cards.MARKER_PREFIX,
    ("merge_critic/critic_refusals.py", "_ask_once"): critic_refusals.CARD_PREFIX,
    ("merge_critic/critic_rounds.py", "ask_once"): critic_rounds.CARD_PREFIX,
    ("started_tickets/asks.py", "record_evidenced_ask"): asks.ASK_PREFIX,
    ("started_tickets/owed_merge_request.py", "ask_over_refusal"): asks.ASK_PREFIX,
    ("user_secrets/claude_relogin.py", "_ask"): claude_relogin.CARD_PREFIX,
}
#: The incoming merge marker and the run decision prefixes are exercised on recorded cards.
_RUNTIME_MARKERS: frozenset[_Site] = frozenset(
    {
        ("merge_gates/merge_ask.py", "apply_answer"),
        ("agents/coordinator_capabilities.py", "ask_about_danger"),
    }
)
#: Producers of cards with no marker, read through the key their reader looks them up by.
_READ_BY_KEY: dict[_Site, str] = {
    ("core/gates/directive_interpret_gate.py", "_record_clarifications"): (
        "teatree.loops.directive_loop.interpret:clarifications_answered"
    ),
    ("core/asking/standing_question.py", "ask_always_or_once"): (
        "teatree.loops.directive_loop.standing_answer:act_on_answer"
    ),
}
_PLANTED = """
import importlib
from teatree.core.asking.ladder import ask as ask_the_admins
from teatree.core.escalation import raise_card as escalation

def aliased(card):
    ask_the_admins("q", card=card, marker="m")

def loaded(card):
    ladder = importlib.import_module("teatree.core.asking.ladder")
    ladder.ask("q", card=card, marker="m")

def composed(facts):
    escalation.raise_card(facts, decision=None)

def parked(card, task):
    DeferredQuestion.record("q", card=card, parked_task=task)
"""


def _ladder_names(tree: ast.Module) -> tuple[set[str], set[str]]:
    asks_, modules = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == _LADDER:
            asks_ |= {alias.asname or alias.name for alias in node.names if alias.name == "ask"}
        elif isinstance(node, ast.ImportFrom) and node.module == "teatree.core.asking":
            modules |= {alias.asname or alias.name for alias in node.names if alias.name == "ladder"}
        elif isinstance(node, ast.Assign) and _LADDER in ast.unparse(node.value):
            modules |= {target.id for target in node.targets if isinstance(target, ast.Name)}
    return asks_, modules


def _produces(call: ast.Call, asks_: set[str], modules: set[str]) -> bool:
    func, carded = call.func, any(keyword.arg == "card" for keyword in call.keywords)
    if isinstance(func, ast.Name):
        return func.id == "raise_card" or (carded and func.id in asks_)
    if not isinstance(func, ast.Attribute):
        return False
    records = func.attr == "record" and ast.unparse(func.value).endswith("DeferredQuestion")
    asks_the_ladder = func.attr == "ask" and isinstance(func.value, ast.Name) and func.value.id in modules
    return func.attr == "raise_card" or (carded and (records or asks_the_ladder))


def _a_row_fact(call: ast.Call) -> bool:
    marker = next((kw.value for kw in call.keywords if kw.arg in {"dedupe_marker", "marker"}), None)
    by_action = isinstance(marker, ast.Call) and ast.unparse(marker.func).endswith("action_marker")
    return by_action or any(keyword.arg in _ROW_FACTS for keyword in call.keywords)


def _producing_calls(tree: ast.Module, path: str) -> dict[_Site, list[ast.Call]]:
    owner = {
        child: function.name
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef)
        for child in ast.walk(function)
    }
    asks_, modules = _ladder_names(tree)
    calls: dict[_Site, list[ast.Call]] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Call) and _produces(node, asks_, modules):
            calls.setdefault((path, owner.get(node, "<module>")), []).append(node)
    return calls


def _producers_in(tree: ast.Module, path: str) -> dict[_Site, bool]:
    return {site: all(map(_a_row_fact, calls)) for site, calls in _producing_calls(tree, path).items()}


type _Function = ast.FunctionDef | ast.AsyncFunctionDef


@dataclass(frozen=True, slots=True)
class _Module:
    module: ModuleType
    tree: ast.Module
    functions: dict[str, list[_Function]]
    owner: dict[ast.AST, _Function]


@cache
def _module(name: str) -> _Module:
    module = import_module(name)
    tree = ast.parse(Path(inspect.getsourcefile(module) or "").read_text(encoding="utf-8"))
    functions: dict[str, list[_Function]] = {}
    owner: dict[ast.AST, _Function] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            functions.setdefault(node.name, []).append(node)
            owner |= dict.fromkeys(ast.walk(node), node)
    return _Module(module, tree, functions, owner)


def _value_of(expr: ast.expr, module: ModuleType, scope: _Function | None = None) -> object:
    if isinstance(expr, ast.Constant):
        return expr.value
    if isinstance(expr, ast.Name):
        if scope is not None:
            for arg in scope.args.args:
                if arg.arg == expr.id and arg.annotation is not None:
                    return _value_of(arg.annotation, module)
        return getattr(module, expr.id, None)
    if isinstance(expr, ast.Attribute):
        return getattr(_value_of(expr.value, module, scope), expr.attr, None)
    return None


def _targets(node: ast.Assign | ast.AnnAssign | ast.NamedExpr) -> list[ast.expr]:
    return node.targets if isinstance(node, ast.Assign) else [node.target]


def _assigned(function: _Function, name: str) -> list[ast.expr]:
    return [
        node.value
        for node in ast.walk(function)
        if isinstance(node, ast.Assign | ast.AnnAssign | ast.NamedExpr)
        and node.value is not None
        and name in {target.id for target in _targets(node) if isinstance(target, ast.Name)}
    ]


def _returned(function: _Function) -> list[ast.expr]:
    return [node.value for node in ast.walk(function) if isinstance(node, ast.Return) and node.value is not None]


def _passed_as(function: _Function, name: str, source: _Module) -> list[tuple[ast.expr, _Function]]:
    """What the module's own calls of *function* pass for its parameter *name*."""
    positional = [arg.arg for arg in (*function.args.posonlyargs, *function.args.args)]
    passed: list[tuple[ast.expr, _Function]] = []
    for call in ast.walk(source.tree):
        callee = call.func if isinstance(call, ast.Call) else None
        if callee is None or getattr(callee, "id", getattr(callee, "attr", "")) != function.name:
            continue
        given = [kw.value for kw in call.keywords if kw.arg == name]
        if name in positional and positional.index(name) < len(call.args):
            given.append(call.args[positional.index(name)])
        passed += [(value, source.owner[call]) for value in given if call in source.owner]
    return passed


def _named_function(value: object) -> tuple[str, str] | None:
    function = getattr(value, "__func__", value)
    return (function.__module__, function.__name__) if inspect.isfunction(function) else None


def _marker_strings(site: _Site) -> set[str]:
    """Every string *site*'s card marker is built from: its literals, the constants it names, its helpers' returns."""
    path, name = site
    origin = f"teatree.{path.removesuffix('.py').replace('/', '.')}"
    source = _module(origin)
    todo = [
        (keyword.value if isinstance(keyword, ast.keyword) else keyword, function, origin)
        for function in source.functions[name]
        for call in _producing_calls(source.tree, path)[site]
        if source.owner.get(call) is function
        for keyword in ([kw for kw in call.keywords if kw.arg in _MARKER_KEYWORDS] or call.args)
    ]
    seen: set[int] = set()
    strings: set[str] = set()
    while todo:
        expr, scope, where = todo.pop()
        if id(expr) in seen:
            continue
        seen.add(id(expr))
        source = _module(where)
        value = _value_of(expr, source.module, scope)
        if isinstance(value, str):
            strings.add(value)
            continue
        if (helper := _named_function(value)) is not None:
            todo += [(r, f, helper[0]) for f in _module(helper[0]).functions[helper[1]] for r in _returned(f)]
            continue
        if isinstance(expr, ast.Name):
            todo += [(assigned, scope, where) for assigned in _assigned(scope, expr.id)]
            todo += [(given, caller, where) for given, caller in _passed_as(scope, expr.id, source)]
        if isinstance(expr, ast.Attribute):
            todo += [(r, f, where) for f in source.functions.get(expr.attr, []) for r in _returned(f)]
        children = (child.value if isinstance(child, ast.keyword) else child for child in ast.iter_child_nodes(expr))
        todo += [(child, scope, where) for child in children if isinstance(child, ast.expr)]
    return strings


def _producers() -> dict[_Site, bool]:
    found: dict[_Site, bool] = {}
    for file in _SRC.rglob("*.py"):
        found |= _producers_in(ast.parse(file.read_text(encoding="utf-8")), str(file.relative_to(_SRC)))
    return found


def _resolved(dotted: str) -> Callable[..., object]:
    module, _, name = dotted.partition(":")
    return getattr(import_module(module), name)


def test_the_walk_finds_an_aliased_or_loaded_ladder_a_composed_card_and_a_row_fact() -> None:
    assert _producers_in(ast.parse(_PLANTED), "planted.py") == {
        ("planted.py", "aliased"): False,
        ("planted.py", "loaded"): False,
        ("planted.py", "composed"): False,
        ("planted.py", "parked"): True,
    }


def test_every_card_producer_is_classed_exactly_once() -> None:
    producers = _producers()
    row_facts = {site for site, by_row in producers.items() if by_row}
    classed = [_PASS_THROUGH, row_facts, set(_APPLIED), set(_READ_ELSEWHERE), set(_READ_BY_KEY)]

    assert set(producers) == set().union(*classed)
    assert sum(map(len, classed)) == len(producers)


def test_every_paired_producer_builds_its_marker_from_the_prefix_it_is_paired_with() -> None:
    paired = {**_APPLIED, **_READ_ELSEWHERE}
    drifted = {
        site: prefix
        for site, prefix in paired.items()
        if site not in _RUNTIME_MARKERS and not any(s.startswith(prefix) for s in _marker_strings(site))
    }

    assert drifted == {}


def test_every_applied_kind_has_a_registered_applier() -> None:
    registered = registered_appliers()

    assert {site: prefix for site, prefix in _APPLIED.items() if prefix not in registered} == {}


def test_every_kind_read_elsewhere_names_a_registered_reader() -> None:
    readers = registered_readers()
    unread = {site for site, prefix in _READ_ELSEWHERE.items() if not isinstance(readers.get(prefix), ReadElsewhere)}

    assert unread == set()
    assert all(callable(_resolved(reader)) for reader in _READ_BY_KEY.values())


def test_no_reader_prefix_overlaps_an_applier_prefix() -> None:
    readers = registered_readers()
    elsewhere = {prefix for prefix, reader in readers.items() if isinstance(reader, ReadElsewhere)}
    applied = set(readers) - elsewhere

    assert {(a, b) for a in elsewhere for b in applied if a.startswith(b) or b.startswith(a)} == set()
