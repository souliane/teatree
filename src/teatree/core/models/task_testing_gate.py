"""Whether a testing result moves its ticket to TESTED, and what a carried failure leaves for the reviewer.

A result advances on a passing run with no failure. A result that records no passing test at all refuses.
A failing entry is carried to the reviewer only when it names a unit-test command (see
:mod:`teatree.core.modelkit.testing_findings`; E2E, builds, lint, type checks and any other command
block) and the tool's own record covers the tested head: every checkout of the ticket exists on disk and
holds a green ``t3 tool verify-gates`` receipt at the clean HEAD the result's ``tested_heads`` records
for it. The failure must also be shown to predate the branch: the entry records that the same command
failed at the merge base (``merge_base_passed: false``), and each checkout's recorded ``merge_base`` is
the one git computes against its target.
The carried failures, each with its command, stay on the ticket under ``testing_findings`` until a later
clean testing round, and every reviewing brief built for the ticket shows them, so a reviewer judges them
instead of the gate wedging the ticket on a slot that cannot run them.
"""

import dataclasses
from collections.abc import Mapping
from typing import TYPE_CHECKING

from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.testing_findings import (
    DEFERRED_SPECS_KEY,
    TESTING_FINDINGS_KEY,
    deferrable_to_e2e,
    describe_finding,
)
from teatree.core.models.task_phase_disposition import (
    PHASE_ACTING_STATES,
    escalate_unmatched_phase_transition,
    record_stuck_transition_question,
)
from teatree.core.models.testing_carried_failures import carried_failures
from teatree.core.models.testing_refusal import gaps_in_testing_result, positive_count, refusal_text
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_e2e_route import change_needs_e2e

if TYPE_CHECKING:
    from teatree.core.models.task import Task

_NOT_CARRIED = (
    "a failing run that is not a named unit-test command which also fails at the merge base, "
    "with a green verify-gates receipt at its tested head"
)


@dataclasses.dataclass(frozen=True, slots=True)
class _Judgement:
    """What one testing result proves on its ticket: whether it advances, and what it leaves behind."""

    refused: bool
    failing: list[object]
    deferred: list[object]


def _judge(result: Mapping[str, object], ticket: Ticket) -> _Judgement:
    runs = result.get("tests_run") or []
    counted = result.get("tests_passed")
    deferred = _deferred_to_e2e(runs, ticket)
    failing = [run for run in _failing(runs) if not any(run is held for held in deferred)]
    failed_count = result.get("tests_failed")
    unnamed = isinstance(failed_count, int) and failed_count > len(failing) + len(deferred)
    passed = _has_a_pass(runs, counted)
    carried = passed and carried_failures(
        failing, unnamed=unnamed, ticket=ticket, tested_heads=result.get("tested_heads")
    )
    blocked = not _well_formed(runs) or ((bool(failing) or unnamed) and not carried)
    return _Judgement(refused=not passed or blocked, failing=failing, deferred=deferred)


def refused_testing_result(task: "Task", result: Mapping[str, object], *, phase: str = "") -> str:
    """Why *result* cannot move *task*'s CODED ticket to TESTED, or ``""``: the one judge every recording door asks.

    Side-effect free. Empty for another phase, a ticket that is not CODED, a result recorded by hand and a
    question for a person, which the completion does not take as a testing verdict either.
    """
    if normalize_phase(phase or task.phase) != "testing" or task.ticket.state not in PHASE_ACTING_STATES["testing"]:
        return ""
    if result.get("recording_source") == "hand" or result.get("needs_user_input") is True:
        return ""
    if not _judge(result, task.ticket).refused:
        return ""
    return refusal_text(gaps_in_testing_result(result) or [_NOT_CARRIED])


def advance_tested_ticket(task: "Task", ticket: Ticket) -> bool:
    """Fire the CODED -> TESTED transition for a completed testing *task*, or record once why it cannot.

    A refused result never reaches here through a recording door: the recorder fails the task with
    :func:`refused_testing_result` first. A completion that bypassed the doors keeps the ticket CODED and
    records the wedge question; it creates no task.
    """
    if ticket.state not in PHASE_ACTING_STATES["testing"]:
        escalate_unmatched_phase_transition(task, phase="testing", ticket=ticket)
        return False
    last_attempt = task.attempts.effective().order_by("-pk").first()
    result = (last_attempt.result if last_attempt and not last_attempt.error else None) or {}
    gated = last_attempt is not None and not task.recorded_by_hand()
    if gated and (refusal := refused_testing_result(task, result, phase="testing")):
        record_stuck_transition_question(task, phase="testing", ticket=ticket, refusal=refusal)
        return False
    judged = _judge(result, ticket)
    findings = [describe_finding(run) for run in judged.failing]
    if not findings and not _has_a_pass(result.get("tests_run"), result.get("tests_passed")):
        record_stuck_transition_question(
            task, phase="testing", ticket=ticket, refusal=refusal_text(gaps_in_testing_result(result))
        )
        return False
    ticket.extra = _with_deferred_specs(ticket.extra, judged.deferred)
    ticket.test(passed=not findings, parent_task=task, schedule_followup=task.mints_next_phase())
    if findings and gated:
        ticket.extra = {**ticket.extra, TESTING_FINDINGS_KEY: findings}
    elif not findings:
        ticket.extra = {key: value for key, value in ticket.extra.items() if key != TESTING_FINDINGS_KEY}
    ticket.save()
    return True


def _deferred_to_e2e(runs: object, ticket: Ticket) -> list[object]:
    """The browser specs the slot could not run, when the ticket's change shows in the application and e2e runs them."""
    entries = [run for run in runs if deferrable_to_e2e(run)] if isinstance(runs, list) else []
    return entries if entries and change_needs_e2e(ticket) else []


def _with_deferred_specs(extra: dict[str, object], deferred: list[object]) -> dict[str, object]:
    names = [str(run.get("name") or run.get("command")) for run in deferred if isinstance(run, dict)]
    kept = {key: value for key, value in extra.items() if key != DEFERRED_SPECS_KEY}
    return {**kept, DEFERRED_SPECS_KEY: names} if names else kept


def _well_formed(runs: object) -> bool:
    """``tests_run`` is a list whose every entry is a mapping with a boolean ``passed``; anything else refuses."""
    return isinstance(runs, list) and all(isinstance(run, dict) and isinstance(run.get("passed"), bool) for run in runs)


def _failing(runs: object) -> list[object]:
    entries = runs if isinstance(runs, list) else []
    return [run for run in entries if not (isinstance(run, dict) and run.get("passed") is True)]


def _has_a_pass(runs: object, counted: object) -> bool:
    """True iff the result records a passing test: an entry with ``passed: true`` or a positive ``tests_passed``."""
    entries = runs if isinstance(runs, list) else []
    if any(isinstance(run, dict) and run.get("passed") is True for run in entries):
        return True
    return positive_count(counted)
