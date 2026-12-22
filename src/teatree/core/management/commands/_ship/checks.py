"""The checks a ticket's change passes before its pull request opens: the one list, asked by both ways a ticket ships.

``pr create`` asks it before the ticket moves, the ship executor before it pushes, so a shipping task that completed
without ``pr create`` is held to the same checks. The answer is kept per commit (``core/models/ticket_status.py``), and
the routes that open a ticket's pull request without shipping it (``pr ensure-pr``, ``pr ensure-remote-pr``,
``t3 fast-push``, the opening push) read that answer.
"""

from collections.abc import Callable, Iterator
from typing import Final

from teatree.core.gates.dod_gate import E2E_EVIDENCE_PENDING_KEY
from teatree.core.management.commands._close_keyword_gate import run_close_keyword_gate
from teatree.core.management.commands._closes_issue_crosscheck import run_closes_issue_crosscheck
from teatree.core.management.commands._pr_preview import PrValidationError, validate_pr_metadata
from teatree.core.management.commands._ship.exec import ShippingGateFailure
from teatree.core.management.commands._ship.fsm import reconcile_fsm_for_ship
from teatree.core.management.commands._ship.gates import (
    BranchCurrencyFailure,
    DebtDeltaGateFailure,
    FleetClaimFenceFailure,
    PrBudgetGateFailure,
    check_shipping_gate,
    run_branch_currency_gate,
    run_debt_delta_gate,
    run_e2e_mandatory_gate,
    run_fleet_claim_fence_gate,
    run_pr_budget_gate,
    ship_head,
)
from teatree.core.management.commands._ship.visual_qa_gate import VisualQAGateFailure, run_visual_qa_gate
from teatree.core.models import Ticket, Worktree
from teatree.core.models.ticket_status import BROWSER_CHECK, record_ship_checks, ship_checks_answer

type ShipCheckFailure = (
    ShippingGateFailure
    | VisualQAGateFailure
    | BranchCurrencyFailure
    | FleetClaimFenceFailure
    | PrBudgetGateFailure
    | DebtDeltaGateFailure
    | PrValidationError
)
type _Check = tuple[str, Callable[[], ShipCheckFailure | None]]

#: What ``pr create --skip-validation`` leaves in the answer: a person had the change's own checks skipped.
SKIPPED_BY_A_PERSON: Final = "--skip-validation"


def run_ship_checks(
    ticket: Ticket, worktree: Worktree, *, skip_visual_qa: str = "", title: str = "", dry_run: bool = False
) -> ShipCheckFailure | None:
    """Everything ``pr create`` asks before the ticket ships, the cheap checks first; the first failure or ``None``.

    The phase check comes second: it reconciles the ticket's state, so the later checks see a shippable one. Its
    refusal is not kept as the commit's answer, because the ship asks for the phases and the review again by itself.
    """
    if (behind := run_branch_currency_gate(ticket, worktree)) is not None:
        record_ship_checks(ticket, ship_head(worktree), refused_by="branch_currency", refusal=behind["error"])
        return behind
    unattested = check_shipping_gate(
        ticket, head=ship_head(worktree), repo=worktree.repo_path, queue_review=not dry_run
    )
    if unattested is not None:
        return unattested
    return run_change_checks(ticket, worktree, skip_visual_qa=skip_visual_qa, title=title)


def run_change_checks(
    ticket: Ticket, worktree: Worktree, *, skip_visual_qa: str = "", title: str = "", waived: str = ""
) -> ShipCheckFailure | None:
    """The checks of the change itself, at the checkout's head; their answer is kept for that commit.

    ``title`` is the explicit ``--title``: the text that ships is the one validated, not the commit subject. A change
    whose checks a person skipped (*waived*) is still held to the budget, the debt check and the fleet claim.
    """
    head = ship_head(worktree)
    checks = _standing(ticket, worktree)
    if not waived:
        checks = [*checks, *_judged(ticket, worktree, skip_visual_qa=skip_visual_qa, title=title)]
    for name, failure in _failures(ticket, head, checks):
        record_ship_checks(ticket, head, refused_by=name, refusal=failure_text(failure))
        return failure
    record_ship_checks(ticket, head, waived=waived)
    return None


def change_refusal(ticket: Ticket, worktree: Worktree, *, title: str) -> str:
    """Why the checks of the change refuse it, in words; ``""`` when they pass.

    The ship executor asks it, and goes by what a person skipped for this commit in ``pr create``.
    """
    waived = (ship_checks_answer(ticket, ship_head(worktree)) or {}).get("waived", "")
    try:
        failure = run_change_checks(ticket, worktree, title=title, waived=waived)
    except SystemExit as refused:
        return str(refused)
    return "" if failure is None else failure_text(failure)


def run_skipped_checks(
    ticket: Ticket, worktree: Worktree, *, skip_mr_format_check: bool, title: str
) -> PrValidationError | None:
    """What still holds for ``--skip-validation``: the title and description format, unless that is skipped too.

    The flag is a person's word in place of the recorded phases, so the ticket's state follows it, or the ship could
    never leave a state before its self-review. The answer for the commit says that the checks were skipped.
    """
    ticket.merge_extra(pop_keys=["visual_qa"])
    reconcile_fsm_for_ship(ticket)
    if not skip_mr_format_check and (malformed := validate_pr_metadata(ticket, worktree, title=title)) is not None:
        return malformed
    record_ship_checks(ticket, ship_head(worktree), waived=SKIPPED_BY_A_PERSON)
    return None


def _failures(ticket: Ticket, head: str, checks: list[_Check]) -> Iterator[tuple[str, ShipCheckFailure]]:
    for name, check in checks:
        try:
            failure = check()
        except SystemExit as refused:
            record_ship_checks(ticket, head, refused_by=name, refusal=str(refused))
            raise
        if failure is not None:
            yield name, failure


def _standing(ticket: Ticket, worktree: Worktree) -> list[_Check]:
    return [
        ("pr_budget", lambda: run_pr_budget_gate(ticket, worktree)),
        ("debt_delta", lambda: run_debt_delta_gate(ticket, worktree)),
        ("fleet_claim", lambda: run_fleet_claim_fence_gate(ticket, worktree)),
    ]


def _judged(ticket: Ticket, worktree: Worktree, *, skip_visual_qa: str, title: str) -> list[_Check]:
    """The overlay's closing words and issues first, then the browser, then what the e2e duty and the text owe."""
    return [
        ("close_keywords", lambda: run_close_keyword_gate(ticket, worktree)),
        ("closed_issues", lambda: run_closes_issue_crosscheck(ticket, worktree)),
        (BROWSER_CHECK, lambda: run_visual_qa_gate(ticket, worktree, skip_reason=skip_visual_qa)),
        ("e2e_evidence", lambda: _note_owed_evidence(ticket, worktree)),
        ("pr_text", lambda: validate_pr_metadata(ticket, worktree, title=title)),
    ]


def _note_owed_evidence(ticket: Ticket, worktree: Worktree) -> None:
    """Without green posted e2e evidence the request still opens; its review request and the merge wait for it."""
    if run_e2e_mandatory_gate(ticket, worktree) is not None:
        ticket.merge_extra(set_keys={E2E_EVIDENCE_PENDING_KEY: True})


def failure_text(failure: ShipCheckFailure) -> str:
    """What a failure says, with the text problems the format check lists and the step that settles it."""
    details, hint = failure.get("details"), failure.get("hint")
    listed = f": {'; '.join(details)}" if isinstance(details, list) and details else ""
    return f"{failure['error']}{listed}{f' {hint}' if hint else ''}"
