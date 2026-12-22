"""The per-phase trailing blocks of the agent system context.

``prompt.build_system_context`` assembles the append; this module owns the block
it appends LAST — the directive set for the dispatched phase. Reviewing,
answering, planning and scanning_news must each RETURN their evidence in the result envelope
rather than write it through a CLI — some because the phase has no shell, reviewing
because maker≠checker reserves the write for a different actor — and the phase
evidence gate refuses a run whose envelope omits it, so each block carries the
envelope directive that keeps the run from being wasted.
"""

import json
import logging
from collections.abc import Callable
from typing import TYPE_CHECKING

from django.core.exceptions import ImproperlyConfigured

from teatree.agents.answering_phase_block import answering_phase_lines
from teatree.agents.coding_prompt import (
    _TEST_SELECTION_LINES,
    PUBLISH_WORK_LINE,
    _coding_phase_directive,
    _testing_phase_lines,
)
from teatree.agents.coordinating_phase_block import coordinating_phase_lines
from teatree.agents.dispatch_preflight import (
    branch_currency_brief_lines,
    declared_seams_brief_lines,
    head_state_brief_lines,
    review_diff_brief_lines,
    round_brief_lines,
    rubric_brief_lines,
    standing_hold_brief_lines,
)
from teatree.agents.envelope_contract import ANTI_VACUITY_BLOCK_LINES, FIX_RECORD_FIELD_LINES, FIX_RECORD_REVIEW_LINES
from teatree.agents.escalation_composing_phase_block import escalation_composing_phase_lines
from teatree.agents.planning_phase_block import planning_return_lines
from teatree.agents.review_slot_evidence import SLOT_TEST_LIMIT_LINES, recorded_plan_lines
from teatree.agents.review_verdict_brief import reviewed_heads_brief_lines
from teatree.agents.scanning_news_phase_block import scanning_news_phase_lines
from teatree.agents.ticket_assessing_phase_block import ticket_assessing_phase_lines
from teatree.core import overlay_loader
from teatree.core.gates.fix_dod_gate import is_fix, missing_fix_record_fields, override_reason
from teatree.core.merge.ticket_resolution import gated_ticket_for_review_task
from teatree.core.modelkit.phase_tools import ENVELOPE_VERDICT_PHASES
from teatree.core.modelkit.phases import CHECKOUT_PHASES, normalize_phase, resolve_fanout_directive
from teatree.core.modelkit.review_contract import ENVELOPE_FINDINGS_RULE
from teatree.core.models import Task
from teatree.core.models.check_first import checked_findings_brief_lines
from teatree.core.models.finding_standard import FINDING_STANDARD, NECESSITY_AND_SCOPE_CHOICES
from teatree.core.models.review_target import assigned_reviewer_identity_for
from teatree.core.models.reviewer_identity import REVIEWER_IDENTITY_INSTRUCTION
from teatree.core.models.rubric_grading_rules import grade_rule_lines
from teatree.core.overlay_loader import get_overlay_for_ticket
from teatree.core.publishing.owner_voice import owner_voice_lines
from teatree.core.review.colleague_mr_rule import COLLEAGUE_MR_RULE
from teatree.core.review.live_head import dispatch_review_target, live_head_at
from teatree.core.review.mr_text import whole_change_brief_lines
from teatree.core.review.nit_lane import nit_comment_rule_lines
from teatree.core.review.review_plan import plan_for_task

if TYPE_CHECKING:
    from teatree.core.overlay import OverlayBase

logger = logging.getLogger(__name__)

# The anti-rubber-stamp contract for a verification brief — prove the change out
# first, then grade every quality dimension.
_VERIFICATION_BRIEF_LINES: tuple[str, ...] = (
    "",
    "VERIFICATION RIGOR:",
    "1. Read the proof first, then reproduce the claimed outcome; summaries and unverified findings are not evidence.",
    "2. Grade correctness, robustness, maintainability, coherence, reliability, and proactivity separately.",
)

#: Appended when the dispatch named the identity: what the agent must do with it, and the one
#: spelling the orchestrator will still refuse rather than replace.
_ASSIGNED_IDENTITY_LINES: tuple[str, ...] = (
    "Return the ASSIGNED `reviewer_identity` verbatim; omission or respelling is replaced.",
    "A maker/coding/loop identity is refused and records nothing.",
)


# The reviewer returns its verdict in the result envelope rather than writing the row
# itself: maker≠checker requires a different actor, so the orchestrator records it
# server-side. The rubric grades ride the SAME envelope for a second reason — an
# instruction in prose can be forgotten across a long review, and one envelope cannot
# record a verdict without the grades.
def _review_verdict_return_lines(identity: str) -> tuple[str, ...]:
    """The verdict-return directive; *identity* is the assigned one, ``""`` to self-name.

    An ASSIGNED identity is a literal to copy, so the agent chooses nothing and the value
    the verdict lands under is the dispatch's; without one — a review answerable for
    no pull request — the agent must satisfy the gate's vocabulary itself.
    """
    return (
        "",
        "RECORD YOUR VERDICT BY RETURNING IT in final JSON; maker≠checker: do NOT try `t3 <overlay> review record`.",
        "The orchestrator records it and releases the review lock:",
        (
            '  "review_verdict": {"verdict": "merge_safe"|"hold"'
            + ('|"unverified"' if identity else "")
            + ', "reviewed_sha": "<full 40-char HEAD SHA>",'
        ),
        f'                     "reviewer_identity": "{identity or REVIEWER_IDENTITY_INSTRUCTION}",',
        '                     "gh_verify_result": "green"|"pending"|"failed",',
        '                     "blast_class": "substrate"|"logic"|"docs",',
        '                     "findings": [{"severity": "...", "kind": "blocking"|"nit"|"note",',
        '                                   "basis": "executed"|"documentation"|"venue_limit",',
        '                              "summary": "...", "file": "...", "line": 0,',
        '                              "subject": "code"|"mr_description"|"commit_message",',
        f"                              {NECESSITY_AND_SCOPE_CHOICES},",
        '                                   "citation": "...", "reproduction": "<run and result, if executed>"}]}',
        FINDING_STANDARD,
        *nit_comment_rule_lines(),
        ENVELOPE_FINDINGS_RULE,
        *(
            (
                "Use unverified with evidence_gaps (ci_unreadable, tests_unavailable, plan_unavailable) "
                + "for unreadable evidence; it cannot clear a merge and re-arms review.",
            )
            if identity
            else ()
        ),
        "Failed check or blocking finding means hold; PASS/LGTM/approve refused.",
        "`reviewed_sha` MUST be the full 40-char SHA you reviewed (`git rev-parse HEAD`):",
        "A verdict for another head is REFUSED; on checkout mismatch return",
        '  "review_head_mismatch": {"observed_sha": "<40-char SHA>", "reason": "<why>"}',
        "without review_verdict or owner question. Factory retries once at the live head; a repeat records a card.",
        *SLOT_TEST_LIMIT_LINES,
        "HOLD needs observed code/check blocker, not a venue limit.",
        "Missing `reviewed_sha` is REFUSED.",
        "Out-of-diff blocking findings are refused without recording.",
        "Branch-only probes may blame main; recheck on the MERGE RESULT.",
        "Use `t3 review merge-tree` (plain directory, never a git worktree),",
        'then add "merge_result_retake": true only if it survives.',
        "No review_verdict fails unless review_venue_limit or review_head_mismatch is returned.",
        *(_ASSIGNED_IDENTITY_LINES if identity else ()),
        *grade_rule_lines(),
        *(("An unverified verdict may leave criteria ungraded; it never authorizes a merge.",) if identity else ()),
        "FAIL is a finding; no bypass overrides it. do NOT run `ticket rubric-grade`.",
    )


def _phase_fanout_directive(task: Task) -> str:
    """Render the registered fan-out directive for *task*'s ``(role, phase)``.

    Headless parity with the interactive composer
    (``loop_dispatch._task_to_dict``): both routes call the single chokepoint
    ``core.phases.resolve_fanout_directive`` so switching the harness
    between interactive and a headless runtime keeps the directive identical.
    A pair absent from the registry renders the empty string.
    """
    return resolve_fanout_directive(task.ticket.role, task.phase)


def _intake_landscape_lines(task: Task) -> tuple[str, ...]:
    """The persisted intake landscape survey block for the planner.

    The intake FSM step (``execute_provision``) baked the survey into a
    ``LandscapeArtifact``; the planner CONSUMES the latest here (as compact JSON)
    instead of re-deriving it. Empty when intake recorded none (forge outage),
    so the planner falls back to ``t3 <overlay> workspace landscape``.
    """
    return intake_survey_lines(intake_survey_json(task))


def intake_survey_lines(survey_json: str) -> tuple[str, ...]:
    if not survey_json:
        return ()
    return (
        "",
        "INTAKE LANDSCAPE SURVEY (produced by ticket-intake — CONSUME, do not re-derive):",
        "Plan AGAINST this: an open PR for the issue → finish+merge it, not fresh; a merged",
        "PR → surface for close; an in-flight worktree → build on it, never overwrite.",
        (
            "fix_first lists open defects and stuck tickets; list red or flaky gates in the touched "
            "area from live checks (or name unreadable checks). A FEATURE waits behind them (Rule 6): "
            "defer or split it, or record the owner's lift in the plan."
        ),
        survey_json,
    )


def intake_survey_json(task: Task) -> str:
    """The latest intake landscape survey as compact JSON, or ``""`` when none persisted.

    Single source of truth for the survey block string, so the byte-budget pass
    can re-derive the exact substring it needs to truncate.
    """
    from teatree.core.models.landscape_artifact import LandscapeArtifact

    untrusted = next(
        filter(None, (overlay.untrusted_text for overlay in overlay_loader.get_all_overlays().values())),
        None,
    )
    latest = LandscapeArtifact.latest_for(task.ticket)
    if latest is None:
        return ""
    survey = json.dumps(latest.survey, sort_keys=True)
    return survey if untrusted is None else untrusted.fence("intake landscape survey", survey)


def embedded_intake_survey_json(task: Task) -> str:
    """The survey block as it appears in *task*'s assembled context, or ``""``.

    Only :func:`_planning_phase_lines` embeds the survey, so on every other phase
    the string is not a substring of the context — offering it to the byte-budget
    pass makes it a phantom block, which can reclaim nothing. Kept here rather
    than at the budget call site so the phase that embeds the survey and the
    phase that declares it budgetable cannot drift apart.
    """
    return intake_survey_json(task) if normalize_phase(task.phase) == "planning" else ""


def _planning_phase_lines(task: Task) -> tuple[str, ...]:
    """The ``PHASE: planning`` block — intake survey, envelope directive."""
    lines = list(_intake_landscape_lines(task))
    lines.extend(planning_return_lines(task.ticket))
    return tuple(lines)


def _reviewing_phase_lines(task: Task) -> tuple[str, ...]:
    """The ``PHASE: reviewing`` block and its review evidence instructions."""
    plan = plan_for_task(task)
    colleague = task.ticket.role == task.ticket.Role.REVIEWER
    reviewer_head_unverified = colleague and plan is None
    unverified_line = (
        "No verified live head is available for this PR. Do not review a stamped SHA or local diff; "
        "return review_venue_limit naming the live head read failure."
    )
    lines = [
        "",
        "PHASE: reviewing",
        *((unverified_line,) if reviewer_head_unverified else ()),
        "1. Do a thorough code review of all changes on this ticket's branch.",
        ("Return required `review_context`: work item URL, documents, analysis."),
        *ANTI_VACUITY_BLOCK_LINES,
        *reviewed_heads_brief_lines(task),
        *_TEST_SELECTION_LINES,
        "Run mutation probes by pinned node id with -n0.",
        "Read check-runs at the reviewed head for whole-tree evidence.",
        "2. Run /t3:next to wrap up.",
        *_VERIFICATION_BRIEF_LINES,
        *_green_proof_binding_lines(task),
        *_review_verdict_return_lines(assigned_reviewer_identity_for(task)),
        *((COLLEAGUE_MR_RULE,) if colleague else ()),
        *standing_hold_brief_lines(task),
        *checked_findings_brief_lines(gated_ticket_for_review_task(task) or task.ticket),
        *rubric_brief_lines(task, plan=plan),
        *declared_seams_brief_lines(task),
        *(plan.brief_lines() if plan is not None else ()),
        *recorded_plan_lines(task),
        *(
            ()
            if reviewer_head_unverified or (plan is not None and plan.delta.case == "delta")
            else review_diff_brief_lines(task)
        ),
    ]
    return tuple(lines)


def _green_proof_binding_lines(task: Task) -> tuple[str, ...]:
    """Bind the reviewer's green-proof to the dispatched head, or ``()``.

    ``t3 tool verify-gates`` grades whatever tree the shell is in, and a reviewer
    never leaves the main clone unless they make a worktree — so it can
    grade ``origin/main`` and exit 0 while the reviewed head is red.
    """
    target = dispatch_review_target(task)
    if target is None:
        return ()
    head = target.head_sha
    if not head and target.bind_live_head:
        head = live_head_at(slug=target.slug, pr_id=target.pr_id, host_kind=target.host_kind).sha
    if not head:
        return ()
    return (
        "",
        f"GREEN-PROOF BINDING: the head under review is {head}.",
        "`t3 tool verify-gates` grades whatever tree your shell is in — from the main clone it",
        "measures the default branch and says nothing about this PR. Bind it to the head, or do",
        "not report it at all:",
        f"  t3 review checkout {target.pr_url or task.ticket.issue_url} --sha {head} --base-dir /var/tmp",
        f"  cd <that dir> && t3 tool verify-gates --expect-sha {head}",
        "Report its exit code WITH the SHA it printed. It covers the prek hooks only — the merge",
        f"authority is the forge's check-runs at {head[:12]}, so read those before grading CI green.",
    )


def _ticket_overlay(task: Task) -> "OverlayBase | None":
    try:
        return get_overlay_for_ticket(task.ticket)
    except ImproperlyConfigured:
        return None


def _shipping_phase_lines(task: Task) -> tuple[str, ...]:
    """The ``PHASE: shipping`` block: the merge request text from the whole change, then the steps it waits for."""
    return (
        "",
        *whole_change_brief_lines(_ticket_overlay(task)),
        "",
        "PHASE: shipping — the steps before it",
        "Before creating the PR, check quality gates: `t3 <overlay> pr check-gates <ticket_id>`.",
        "A phase it lists as `missing` is another run's step. You can't do it or record it here:",
        '1. Queue it: `t3 <overlay> tasks create <ticket_id> --phase <phase> --reason "<what is missing>"`.',
        "2. Name it in your result and stop. A review that passes queues the shipping again.",
        "With nothing missing, create the PR: `t3 <overlay> pr create <ticket_id>`.",
        "If it refuses and you can't settle the reason yourself, the PR is not open: say so in your result and stop",
        "with your question on an owner card. The admin reads that card, so name no tool, command or id on it.",
    )


def phase_specific_lines(
    task: Task, skills: list[str], *, stage_exclude: frozenset[str] = frozenset()
) -> tuple[str, ...]:
    """The per-phase trailing block for ``build_system_context``, or ``()``.

    Dispatches on the canonical phase token. coding/shipping carry their
    existing directives; any registered ``(role, phase)`` additionally surfaces
    its fan-out directive. One ``(role, phase)`` pair maps to one
    block — they are mutually exclusive on the canonical phase. *stage_exclude*
    keeps the phase's stage skills out of the coding force-load block (they are
    embedded in full instead).
    """
    phase = normalize_phase(task.phase)
    if phase == "docs_refresh":
        from teatree.agents.docs_refresh_input import docs_refresh_phase_lines

        block = docs_refresh_phase_lines(task)
    elif phase == "coding":
        block = (
            "",
            "PHASE: coding — builder dispatch contract",
            *head_state_brief_lines(task),
            *round_brief_lines(task),
            *_coding_phase_directive(skills, stage_exclude=stage_exclude),
        )
    else:
        builder = _PHASE_BLOCK_BUILDERS.get(phase)
        block = builder(task) if builder is not None else ()
        if phase in _WORKER_EXECUTION_COMMANDS:
            block = (
                *block,
                "",
                f"PHASE: {phase} — execute on the current worker under its existing write approval policy.",
                _WORKER_EXECUTION_COMMANDS[phase],
            )
        if phase == "debugging":
            block = (*block, *round_brief_lines(task), PUBLISH_WORK_LINE)
    if fanout := _phase_fanout_directive(task):
        block = (*block, fanout) if phase == "reviewing" else (*block, "", f"PHASE: {phase}", fanout)

    try:
        offered = (overlay.phase_brief_lines for overlay in overlay_loader.get_all_overlays().values())
        phase_brief_lines = next((hook for hook in offered if hook is not None), None)
    except ImproperlyConfigured:
        phase_brief_lines = None
    overlay_lines = phase_brief_lines(task, phase) if phase_brief_lines is not None else ()
    return (
        *_branch_currency_lines(task, phase),
        *block,
        *_fix_record_lines(task, phase),
        *overlay_lines,
        *owner_voice_lines(task),
    )


def _branch_currency_lines(task: Task, phase: str) -> tuple[str, ...]:
    """A run that works on the branch is told how it stands against its target, and to merge in what it lacks."""
    if phase not in CHECKOUT_PHASES:
        return ()
    return ("", f"PHASE: {phase} — branch-currency preflight", *branch_currency_brief_lines(task))


#: Phases whose agent is the one FIXING the defect, so it is the actor that can state
#: the root cause. Mirrors ``transient_requeue_correction.CORRECTIVE_PHASES``.
_FIXING_PHASES = frozenset({"coding", "debugging"})

_WORKER_EXECUTION_COMMANDS = {
    "bughunt": "Inspect and reproduce candidates before reporting each finding.",
    "restating": (
        "Read only: restate the ask as your brief says, or answer a read-only ask with a report; "
        "never edit, branch, push, open a merge request or write a ticket."
    ),
    "dogfood_smoke": "Run `t3 dogfood overlay-provision-smoke` for the configured overlay and report its result.",
}


SHIPPING_FIX_RECORD_NOTICE = (
    "A `pr create` refused only for the missing record ships once this result is recorded, "
    "so do not report the run failed for it."
)


def _fix_record_lines(task: Task, phase: str) -> tuple[str, ...]:
    """The FixRecord return directive for a fixing phase on a fix ticket, or the review of a fix PR, else ``()``."""
    if phase in _FIXING_PHASES and is_fix(task.ticket):
        return FIX_RECORD_FIELD_LINES
    if phase in ENVELOPE_VERDICT_PHASES and (gated := gated_ticket_for_review_task(task)) and is_fix(gated):
        return FIX_RECORD_REVIEW_LINES
    if (
        phase == "shipping"
        and is_fix(task.ticket)
        and not override_reason(task.ticket)
        and missing_fix_record_fields(task.ticket)
    ):
        return (*FIX_RECORD_FIELD_LINES, SHIPPING_FIX_RECORD_NOTICE)
    return ()


#: Per-phase trailing-block builders (excluding coding, which needs *skills* +
#: *stage_exclude* and stays a special case in ``phase_specific_lines``). Keyed
#: on the canonical phase token; a phase absent here carries no trailing block.
_PHASE_BLOCK_BUILDERS: dict[str, Callable[[Task], tuple[str, ...]]] = {
    "planning": _planning_phase_lines,
    "testing": _testing_phase_lines,
    "reviewing": _reviewing_phase_lines,
    "answering": answering_phase_lines,
    "coordinating": coordinating_phase_lines,
    "escalation_composing": escalation_composing_phase_lines,
    "ticket_assessing": ticket_assessing_phase_lines,
    "scanning_news": lambda _task: scanning_news_phase_lines(),
    "shipping": _shipping_phase_lines,
}
