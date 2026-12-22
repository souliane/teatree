"""Only the ladder records a question, so a closed list of card kinds means something; the rest shrinks to it."""

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
LADDER = "src/teatree/core/asking/ladder.py"
_MIN_LADDER_CALLS = 2
#: Producers still recording a question themselves; each moves into the ladder, and this set only shrinks.
NOT_YET_ROUTED: frozenset[str] = frozenset(
    {
        "hooks/scripts/deferred_question_record.py",
        "src/teatree/agents/own_pr_review_head.py",
        "src/teatree/agents/reactive_envelope_recorders.py",
        "src/teatree/agents/review_checks_contradiction_latch.py",
        "src/teatree/core/answering/escalation.py",
        "src/teatree/core/answering/record_settling.py",
        "src/teatree/core/asking/standing_question.py",
        "src/teatree/core/escalation/raise_card.py",
        "src/teatree/core/factory/parked_ticket_decision.py",
        "src/teatree/core/gates/directive_interpret_gate.py",
        "src/teatree/core/gates/gate_escape_request.py",
        "src/teatree/core/gates/merge_item_waiver.py",
        "src/teatree/core/issue_writes/held_description.py",
        "src/teatree/core/management/commands/recipe.py",
        "src/teatree/core/merge/void_request.py",
        "src/teatree/core/models/task_phase_disposition.py",
        "src/teatree/core/provision/failure_question.py",
        "src/teatree/core/question_heal.py",
        "src/teatree/core/review/mr_state_question.py",
        "src/teatree/core/review/owner_waits.py",
        "src/teatree/core/tasks.py",
        "src/teatree/core/worktree/survivor_notice.py",
        "src/teatree/core/worktree/unshipped_work.py",
        "src/teatree/loop/own_mr_fix_rounds.py",
        "src/teatree/loop/pr_stall.py",
        "src/teatree/loop/scanners/board_reconcile_issue_reopen.py",
        "src/teatree/loop/scanners/inert_gate_questions.py",
        "src/teatree/loop/scanners/override_lift.py",
        "src/teatree/loop/scanners/triage_cards.py",
        "src/teatree/loops/directive_loop/revert.py",
        "src/teatree/loops/dream/lesson_digest.py",
        "src/teatree/loops/timer_chains.py",
        "src/teatree/merge_critic/critic_refusals.py",
        "src/teatree/merge_critic/critic_rounds.py",
        "src/teatree/ticket_intake/intake_start_gate.py",
        "src/teatree/merge_gates/merge_ask.py",
        "src/teatree/merge_gates/merge_request_review_head.py",
        "src/teatree/ops/models/intake_refusal_notice.py",
        "src/teatree/operators/onboarding_smoke.py",
        "src/teatree/owner_asks/cards.py",
        "src/teatree/started_tickets/asks.py",
        "src/teatree/started_tickets/parks.py",
    }
)


def _recording_modules() -> dict[str, int]:
    found: dict[str, int] = {}
    for root in (REPO_ROOT / "src", REPO_ROOT / "hooks"):
        for path in sorted(root.rglob("*.py")):
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
                if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and _records(node.func):
                    relative = str(path.relative_to(REPO_ROOT))
                    found[relative] = found.get(relative, 0) + 1
    return found


def _records(func: ast.Attribute) -> bool:
    target = ast.unparse(func.value)
    return (func.attr == "record" and target.endswith("DeferredQuestion")) or (
        func.attr == "create" and target.endswith("DeferredQuestion.objects")
    )


def test_no_module_records_a_question_unless_it_is_the_ladder_or_listed() -> None:
    assert sorted(set(_recording_modules()) - {LADDER} - NOT_YET_ROUTED) == []


def test_the_walk_still_sees_the_ladder_record_through_its_two_doors() -> None:
    assert _recording_modules().get(LADDER, 0) >= _MIN_LADDER_CALLS


def test_the_list_of_unrouted_producers_names_only_modules_that_still_record() -> None:
    assert sorted(NOT_YET_ROUTED - set(_recording_modules())) == []
