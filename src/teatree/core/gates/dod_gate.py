"""Definition-of-Done gate: a UI-visible ticket needs a green local, QA or DEV E2E run.

A ticket whose change is visible in the UI is not "done" without the local-stack
end-to-end run: a check deferred past the merge finds missing scope too late.
This module is the deterministic form of that rule.

The check is a pure function over durable state — no network, no clock beyond
what the recipe already stamped:

UI-visible
    A ticket is UI-visible when at least one of its scoped ``repos`` is in the
    active overlay's ``config.frontend_repos``. An overlay with no frontend
    repos configured has no UI-visible tickets, so the gate never fires for a
    backend-only overlay. This reuses the existing overlay signal rather than
    inventing a new label; ``frontend_repos`` is per-overlay configurable.

Satisfying artifact
    A durable ``e2e_recipe.last_run`` with ``result == "green"`` AND ``env`` in
    :data:`ACCEPTED_ENVS` — a green run of the teatree-managed local stack, or of
    the tenant's QA or DEV environment, where a configuration fix lives. A run
    with no ``env`` (an old record) and a ``stack`` run are treated
    conservatively as not accepted. An agent slot cannot run ``e2e run <work-item>``,
    so the same run recorded by ``lifecycle record-e2e-run`` also counts: a green
    ``E2eMandatoryRun`` on an accepted target whose evidence is posted on a forge
    note, at the head of one of the ticket's checkouts, with no red run at that head.

Escape hatch
    ``ticket.extra['dod_e2e_override']`` with a non-empty ``reason`` makes the
    gate pass. This is the explicit, audited bypass for a genuinely non-UI or
    exempt ticket the heuristic mis-flags — the gate can never hard-trap a
    legitimate ticket.

The gate is invoked from the ``Ticket.ship()`` transition body — the single
DoD chokepoint every ship path (the loop, ``pr create``, a direct
``ticket transition ship``) funnels through, mirroring the existing
``_refuse_if_worktree_dirty`` preflight. On a block it raises
:class:`DodLocalE2EError`; the transition does not advance.
"""

import logging
from collections.abc import Generator
from contextlib import contextmanager
from typing import TYPE_CHECKING

from django.core.exceptions import ImproperlyConfigured

from teatree.core.intake.e2e_workitem import load_recipe
from teatree.core.modelkit.e2e_lane import SpecLeg
from teatree.core.modelkit.gate_registry import get_gate, register_gate
from teatree.core.modelkit.git_observations import WorktreeProbeUnverifiableError, checkout_reads
from teatree.core.models.e2e_mandatory_run import E2eMandatoryRun
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.ticket_checkouts import checkout_heads, e2e_run_heads
from teatree.core.models.ticket_e2e_heads import e2e_bypass_heads, e2e_heads
from teatree.core.models.types import DodE2EOverride
from teatree.core.overlay_loader import frontend_repos_for_overlay

#: Set when ``pr create`` opened a display-impacting MR before its published E2E evidence existed.
E2E_EVIDENCE_PENDING_KEY = "e2e_evidence_pending"

if TYPE_CHECKING:
    from teatree.core.models.ticket import Ticket
    from teatree.core.models.types import DodE2EViolation

logger = logging.getLogger(__name__)

ACCEPTED_ENVS = frozenset({"local", "qa", "dev"})
GREEN_RESULT = "green"


class DodLocalE2EError(InvalidTransitionError):
    """A ship transition was refused: a UI-visible ticket has no green local, QA or DEV E2E run.

    A subclass of :class:`InvalidTransitionError` (sibling of
    ``DirtyWorktreeError``) so the loop's ``Task.complete()`` outer atomic
    rolls the ship advance back and the FSM stays put, exactly like the
    dirty-worktree preflight. The message names the override escape hatch so
    the operator can unblock a legitimately-exempt ticket without code.
    """


class _UiVisibilityUndeterminedError(Exception):
    """The overlay's frontend-repo config could not be resolved.

    Raised internally only when ``ticket.overlay`` resolves to no registered
    overlay at all — a removed overlay, a typo, a synthetic tag. The gate
    cannot tell whether such a ticket is UI-visible, so it must NOT silently
    treat it as backend-only. A safety gate fails CLOSED: ``is_ui_visible``
    maps this to "presumed UI-visible" so the DoD check still runs, and the
    override / artifact escape hatches in ``check_local_e2e_dod`` keep it
    from ever locking out.
    """


def _frontend_repos(ticket: "Ticket") -> list[str]:
    """The active overlay's configured frontend repos.

    Raises :class:`_UiVisibilityUndeterminedError` only when the
    overlay resolves to nothing registered — the genuinely-undetermined case
    the caller must fail closed on rather than infer "not UI-visible" from
    the absence of an answer.
    """
    try:
        return frontend_repos_for_overlay(ticket.overlay or None)
    except ImproperlyConfigured as exc:
        raise _UiVisibilityUndeterminedError(str(exc)) from exc


def is_ui_visible(ticket: "Ticket") -> bool:
    """True iff a scoped repo of *ticket* is in the overlay's frontend repos and its diff can show in the application.

    A ticket with **no scoped repos** is never UI-visible — there is nothing
    that could intersect ``frontend_repos`` — so the answer is deterministic
    regardless of overlay resolvability; the fail-closed branch is reserved
    for the genuinely-ambiguous case (repos exist but cannot be classified).

    Fails CLOSED on an undeterminable overlay config: when the ticket
    HAS scoped repos but the gate cannot resolve the overlay's
    ``frontend_repos``, it presumes the ticket UI-visible (returns ``True``)
    and logs loudly, so a misconfigured instance cannot silently SKIP the
    safety gate. The override and green-artifact escape hatches downstream
    keep this fail-closed posture from becoming a hard lockout.
    """
    repos = ticket.repos or []
    if not repos:
        return False
    try:
        frontend = set(_frontend_repos(ticket))
    except _UiVisibilityUndeterminedError as exc:
        logger.warning(
            "DoD local-E2E gate: cannot resolve UI-visibility for ticket %s (%s); "
            "failing CLOSED — presuming UI-visible so the gate is not silently skipped. "
            "Record an override or a green local, QA or DEV E2E run to proceed.",
            ticket.pk,
            exc,
        )
        return True
    if not frontend or not any(repo in frontend for repo in repos):
        return False
    return _diff_is_visible(ticket)


def _diff_is_visible(ticket: "Ticket") -> bool:
    """The mandatory-E2E gate's verdict on the checkouts' diff, so a frontend repo whose diff shows nothing passes.

    With no checkout to read the diff of, the repo answer stands: a frontend repo is presumed visible.
    """
    from teatree.core.models.ticket_e2e_route import diff_display_impacting

    verdict = diff_display_impacting(ticket)
    return True if verdict is None else verdict


def has_green_e2e_artifact(ticket: "Ticket") -> bool:
    """True iff a GREEN run on an accepted env (local, QA or DEV) is recorded in the recipe or at a checkout head.

    A red run, a run with no recorded env and a ``stack`` run all return ``False``; so do a slot-recorded
    run whose evidence was never posted on a forge note and a run at a sha no checkout of the ticket holds.
    A diff that changes e2e specs needs recorded runs naming each one, which the recipe's last run cannot.

    A malformed ``last_run`` (corrupt durable JSON that deserialised to a
    non-mapping — a string, list, …) is treated as "no valid artifact": the
    DoD is conservatively unmet, not an unhandled raise. The gate would
    rather refuse the ship than crash on garbage state.
    """
    inputs = ticket.e2e_gate_inputs() if ticket.pk is not None else None
    if inputs is not None and (inputs.missing_spec or inputs.unread_requirements):
        return False
    legs = () if inputs is None else inputs.required_legs
    last_run = load_recipe(ticket).last_run
    if (
        not legs
        and isinstance(last_run, dict)
        and last_run.get("result") == GREEN_RESULT
        and last_run.get("env") in ACCEPTED_ENVS
    ):
        return True
    if inputs is not None and legs:
        return all(
            _has_published_green_run_at_checkout_head(ticket, checkout.required_legs, head=checkout.head_sha)
            for checkout in inputs.checkouts
            if checkout.required_legs
        )
    return _has_published_green_run_at_checkout_head(ticket, ())


def _has_published_green_run_at_checkout_head(ticket: "Ticket", legs: tuple[SpecLeg, ...], *, head: str = "") -> bool:
    """Green runs serving *legs*, posted on a forge note at an e2e head on an accepted target, and no red run."""
    if ticket.pk is None:
        return False
    checked = checkout_heads(ticket)
    if not checked:
        return False
    runs = E2eMandatoryRun.objects.filter(ticket=ticket)
    red = runs.filter(head_sha__in=e2e_run_heads(ticket, checked), result=E2eMandatoryRun.Result.RED)
    if red.exists():
        return False
    green = runs.filter(
        head_sha__in=e2e_run_heads(ticket, (head,) if head else e2e_heads(ticket)),
        result=GREEN_RESULT,
        target__in=ACCEPTED_ENVS,
    )
    return green.published().satisfies(legs)


def override_reason(ticket: "Ticket") -> str:
    """The recorded escape-hatch reason, or ``""`` when none is set or it was recorded for another head."""
    override = (ticket.extra or {}).get("dod_e2e_override") or {}
    head = str(override.get("head", ""))
    if head and head not in e2e_bypass_heads(ticket):
        return ""
    return str(override.get("reason", "")).strip()


def record_override(ticket: "Ticket", reason: str, by: str, *, head: str = "") -> DodE2EOverride:
    """Record the escape hatch with a non-blank *reason*, for every head or only *head*; the caller refuses a blank."""
    from django.utils import timezone

    override = DodE2EOverride(reason=reason.strip(), by=by.strip(), at=timezone.now().isoformat(), head=head)
    ticket.merge_extra(set_keys={"dod_e2e_override": override})
    return override


def check_local_e2e_dod(ticket: "Ticket") -> None:
    """Refuse the ship transition when a UI-visible ticket lacks a green local, QA or DEV E2E run.

    Order of short-circuits (cheapest, most-permissive first):

    1. Not UI-visible → pass (the gate only governs user-visible work).
    2. A recorded override reason → pass (logged for audit).
    3. A green E2E artifact on an accepted env, or an e2e blocked outside the factory → pass.
    4. Otherwise → raise :class:`DodLocalE2EError`.

    A checkout git cannot read refuses: the gate never judges the readable ones alone.
    """
    with _refusing_unread_checkouts(ticket):
        _check_local_e2e_dod(ticket)


def _check_local_e2e_dod(ticket: "Ticket") -> None:
    if not is_ui_visible(ticket):
        return
    from teatree.core.gates.e2e_waiver import take_owner_e2e_waiver

    # A ticket the sync has not saved yet has no checkout and no waiver to take.
    for head in e2e_bypass_heads(ticket) if ticket.pk is not None else ():
        take_owner_e2e_waiver(ticket, head)
    reason = override_reason(ticket)
    if reason:
        logger.info(
            "DoD local-E2E gate overridden for ticket %s: %s",
            ticket.pk,
            reason,
        )
        return
    if has_green_e2e_artifact(ticket):
        return
    if blocked := ticket.e2e_blocked_outside():
        logger.info("DoD local-E2E gate passed for ticket %s: %s", ticket.pk, blocked)
        return
    msg = (
        f"Refusing to ship ticket {ticket} — it is UI-visible (a frontend repo is in "
        f"scope) but has no green E2E artifact on {', '.join(sorted(ACCEPTED_ENVS))}. Run the E2E "
        f"first (`t3 <overlay> e2e run <work-item>`; in an agent slot `run e2e --target local|qa|dev`, post the "
        f"evidence with `pr post-test-plan`, then `lifecycle record-e2e-run <id> --head-sha <checkout head> "
        f"--posted-url <note link> --target <the target>`); a run "
        f"after the merge does not satisfy the Definition of Done. If this ticket is genuinely "
        f"non-UI or exempt, ask the owner to waive it on a card: "
        f"`t3 <overlay> ticket dod-override <id> --reason '<why>'`; only the owner's approval, their reply on "
        f"Slack to that card, waives the commit."
    )
    raise DodLocalE2EError(msg)


_DOD_VIOLATION_KEY = "dod_e2e_violation"


def _is_post_ship_state(state: str) -> bool:
    """True iff *state* is at or past PR_OPENED on the lifecycle.

    Every such state is downstream of a successful ship: PR_OPENED, the higher
    REVIEW_REQUESTED (reached via ``ship() → request_review()``), and the terminal
    MERGED / DELIVERED. A sync writer that grants any of these on a
    UI-visible ticket with no local E2E bypasses the ``ship()`` DoD gate.
    """
    from teatree.core.models.ticket import Ticket

    return Ticket.state_index(state) >= Ticket.state_index(Ticket.State.PR_OPENED)


def sync_gate_allows(ticket: "Ticket", inferred_state: str) -> bool:
    """True iff automated sync may grant *inferred_state* on *ticket*.

    The single DoD decision every sync writer shares: a pre-ship
    state is always allowed; a post-ship state (>= PR_OPENED) is allowed only
    when the gate's own decision (:func:`check_local_e2e_dod`) passes — the
    same UI-visible / override / green-artifact policy the ``ship()``
    transition enforces. This is what stops automated PR sync from advancing
    a UI-visible no-E2E ticket past ship outside the FSM.
    """
    if not _is_post_ship_state(inferred_state):
        return True
    try:
        check_local_e2e_dod(ticket)
    except DodLocalE2EError:
        return False
    return True


def workflow_capped_state(ticket: "Ticket", inferred_state: str) -> str:
    """Cap a NON-terminal sync-inferred state at the DoD gate, demoting to WORK_STARTED.

    For workflow states inferred from a live, still-open PR (PR_OPENED:
    non-draft no-approvals, REVIEW_REQUESTED: non-draft with approvals / a requested
    reviewer). When the gate refuses, the sync demotes to WORK_STARTED — "an open
    non-draft PR exists, but the DoD is not yet met" — and leaves the ship
    transition for the ``ship()`` path to own once the local E2E lands.
    Pre-ship states and a gate-allowed post-ship state pass through unchanged,
    so normal pre-ship PR-state syncing is preserved.

    Terminal states that reflect an external fact (a genuinely merged or
    deployed PR) must NOT be routed here — demoting them would make the
    ticket contradict reality. Use :func:`record_terminal_dod_violation`
    for those.
    """
    from teatree.core.models.ticket import Ticket

    if sync_gate_allows(ticket, inferred_state):
        return inferred_state
    logger.info(
        "PR sync withheld post-ship state %s for ticket %s: DoD local-E2E gate not "
        "satisfied; leaving the ship transition to own it.",
        inferred_state,
        ticket.pk,
    )
    return Ticket.State.WORK_STARTED


def record_terminal_dod_violation(ticket: "Ticket", terminal_state: str) -> None:
    """Surface a DoD violation on a TERMINAL state that reflects external reality.

    A genuinely merged/deployed PR is a fact the sync must follow — demoting
    the ticket to WORK_STARTED would make it lie about reality (its own bug, and
    inconsistent with how the ``reconcile_merged`` FSM keystone follows an
    authorised post-hoc merge). The gate's purpose is to stop ADVANCING to a
    post-ship state without a local E2E, not to rewrite terminal reality.

    So for MERGED / DELIVERED the writer keeps the terminal state but, when
    the DoD was not met, records a durable ``dod_e2e_violation`` marker and
    logs loudly so the gap is auditable rather than silent. A no-op when the
    gate would have allowed the state (UI-visible with a green E2E run /
    override, or not UI-visible).
    """
    if sync_gate_allows(ticket, terminal_state):
        return
    logger.warning(
        "DoD local-E2E gate VIOLATED on terminal state %s for ticket %s: a UI-visible "
        "ticket reached a terminal state with no green E2E artifact on local, QA or DEV. The "
        "terminal state reflects external reality and is kept; recording a durable "
        "dod_e2e_violation marker for audit.",
        terminal_state,
        ticket.pk,
    )
    existing = (ticket.extra or {}).get(_DOD_VIOLATION_KEY)
    if isinstance(existing, dict) and existing.get("state") == terminal_state:
        return
    marker: DodE2EViolation = {
        "state": terminal_state,
        "at": _now_iso(),
        "detail": "terminal state synced without a green E2E artifact on local, QA or DEV",
    }
    ticket.merge_extra(set_keys={_DOD_VIOLATION_KEY: marker})


def _now_iso() -> str:
    from django.utils import timezone

    return timezone.now().isoformat()


def check_e2e_before_review(ticket: "Ticket") -> None:
    """Refuse the review request until a published green E2E run, or the change's e2e exemption, backs the MR."""
    with _refusing_unread_checkouts(ticket):
        _check_e2e_before_review(ticket)


def _check_e2e_before_review(ticket: "Ticket") -> None:
    get_gate("local_e2e_dod")(ticket)
    owed = _e2e_owed_before_review(ticket) and not has_green_e2e_artifact(ticket)
    if not owed:
        return
    if exemption := ticket.e2e_exemption():
        logger.info("E2E-before-review gate passed for ticket %s: %s", ticket.pk, exemption)
        return
    msg = (
        f"Refusing the review request for ticket {ticket} — its MR opened while the change is "
        "customer-display-impacting with no published green E2E run at its head. Run the E2E, post the evidence "
        "on the MR and record it with `lifecycle record-e2e-run`; the review request follows by itself."
    )
    raise DodLocalE2EError(msg)


@contextmanager
def _refusing_unread_checkouts(ticket: "Ticket") -> Generator[None]:
    try:
        with checkout_reads(strict=True):
            yield
    except WorktreeProbeUnverifiableError as exc:
        msg = f"Refusing the e2e gate of ticket {ticket} — {exc}; it passes once every checkout can be read"
        raise DodLocalE2EError(msg) from exc


def _e2e_owed_before_review(ticket: "Ticket") -> bool:
    """The opened MR recorded the evidence as owed, or its checkouts change runtime frontend code, however it opened."""
    if (ticket.extra or {}).get(E2E_EVIDENCE_PENDING_KEY):
        return True
    inputs = ticket.e2e_gate_inputs() if ticket.pk is not None else None
    return inputs is not None and inputs.frontend


register_gate("local_e2e_dod", check_local_e2e_dod)
register_gate("e2e_before_review", check_e2e_before_review)
