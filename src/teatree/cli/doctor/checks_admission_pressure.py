"""``_check_*`` probes for admission pressure and lane occupancy, invoked by `t3 doctor check`.

Split out of :mod:`teatree.cli.doctor.checks_loop` when the two grew past the module
health cap together. These are the checks that read the admission
governor's view of the box — intake budget, pressure band, lane occupancy and drain
starvation — as opposed to loop *scheduling* staleness, which stays in ``checks_loop``.

Each helper is narrow (single concern, single ``typer.echo`` path) and returns
``bool`` for pass/fail aggregation by :func:`teatree.cli.doctor.run_checks.run_doctor_checks`.
"""

import typer

from teatree.cli.doctor.crashed_check import crashed_check


def _check_intake_budget_deadlock() -> bool:
    """FAIL when issue intake sits at a full budget with nothing progressing.

    Two stalled claims at a budget of two stop the factory admitting any work at all,
    and nothing surfaces it: a full budget makes the scanner factory return ``None``, so
    the tick does nothing and reports success while labelled issues pile up unreachable.

    The signature is a full budget held ENTIRELY by claims with no active task and no
    open PR — busy is normal, going nowhere is not. Unlike ``_check_marker_jam`` (which
    warns only once a release grace has already expired) this HARD-FAILs, and fires
    while the graces are still running. A read that crashes is a FAIL.

    Read-only, deliberately: the "is this holder's PR still open?" evidence comes from
    ``PullRequest.state``, and keeping that field honest belongs to the writers — the
    merge chokepoint stamps it the instant a merge lands, and the intake tick reconciles
    the holders' rows against the forge before every budget read. Probing the
    forge here instead would let a diagnostic mutate the state it reports on.
    """
    from teatree.core.intake.budget import IntakeBudget, read_intake_budget
    from teatree.core.intake.concurrency import resolve_intake_concurrency
    from teatree.core.models import ImplementedIssueMarker, Ticket

    try:
        claimed = ImplementedIssueMarker.objects.exclude(state__in=ImplementedIssueMarker.State.terminal())
        started = Ticket.objects.filter(role=Ticket.Role.AUTHOR).exclude(state__in=Ticket.finished_states())
        occupied = {*claimed.values_list("overlay", flat=True), *started.values_list("overlay", flat=True)}
        jammed: list[IntakeBudget] = []
        for overlay in sorted(occupied):
            limit = resolve_intake_concurrency()
            budget = read_intake_budget(overlay, limit)
            if budget.deadlocked:
                jammed.append(budget)
    except Exception as exc:  # noqa: BLE001 — doctor check must never crash the run
        return crashed_check("Intake-budget deadlock", exc)
    for budget in jammed:
        unfreeable = ", ".join(slot.issue_url for slot in budget.holders if not slot.claimed)
        remedy = "free the budget with `t3 loop reclaim-markers`"
        if unfreeable:
            remedy += f"; a started ticket with no claim marker ({unfreeable}) is freed only by settling or ignoring it"
        typer.echo(f"FAIL  {budget.report()} — no held slot is progressing, so no new issue can be admitted; {remedy}.")
    return not jammed


def _check_box_occupancy() -> bool:
    """Show the measured admission count, reserved seat, sources and holding line."""
    from teatree.core.admission.measured_runtime import report_only
    from teatree.core.agent_admission import headless_admission_status
    from teatree.core.models import Task

    try:
        with report_only():
            status = headless_admission_status()
        agents = Task.objects.claimed_agent_count()
    except Exception as exc:  # noqa: BLE001 — doctor check must never crash the run
        return crashed_check("Box-occupancy", exc)
    level = "WARN" if status.capacity.hold else "OK  "
    typer.echo(f"{level}  Box occupancy — factory agents in flight: {agents}; {status.line()}")
    return True


def _check_orphaned_process_groups() -> bool:
    """WARN on each process group whose leader is gone and which is still burning.

    The explanation ``_check_box_occupancy`` above cannot give. A leftover group can run for days and take much
    of the admitted capacity. Nothing owned it, nothing reaped it, and
    it read harmless on every per-process metric: niced, mostly sleeping, ~0.0% CPU. Load
    average counts runnable threads rather than CPU, and load average is what the governor
    throttles on, so the report names the load cost beside the numbers that look fine.

    Advisory, exactly like its sibling: a leaderless group is a fact about the machine, and
    reddening the run on one would train the operator to ignore a red run. A gap is
    reported rather than swallowed — an unreadable table must never read as "no orphans".
    A read that crashes is a FAIL.
    """
    from teatree.core.cleanup.orphan_process_groups import ORPHAN_GROUP_MIN_AGE_HOURS, survey_orphan_groups

    try:
        survey = survey_orphan_groups(min_age_seconds=ORPHAN_GROUP_MIN_AGE_HOURS * 3600)
    except Exception as exc:  # noqa: BLE001 — doctor check must never crash the run
        return crashed_check("Orphaned-process-group", exc)
    for gap in survey.gaps:
        typer.echo(f"WARN  Orphaned-group scan is blind here: {gap}.")
    for group in survey.groups:
        typer.echo(
            f"WARN  Leaderless process group stealing admitted capacity — {group.report()}. "
            "Per-process CPU can read near-zero while the group stays runnable, and load "
            "average — not CPU — is what the admission governor throttles on. Reclaim with: "
            f"{group.remedy()}.",
        )
    return True


def _check_starved_intake_candidates() -> bool:
    """WARN on each issue intake keeps judging admissible and never has the budget to claim.

    The complement of :func:`_check_intake_budget_deadlock`, which fires only when the
    held slots are going nowhere. A budget that turns over correctly and hands every
    freed slot to a newer issue is a healthy-looking factory with an issue in it that
    never starts.

    Reads the ledger the intake scanner syncs on each discovery pass, so it costs no
    forge call and names an issue only while it is STILL waiting. Advisory: age ordering
    is what stops the starvation, and a long wait behind a full budget is legitimate —
    the operator needs to see it, not have the doctor go red over it. A read that crashes is a FAIL.
    """
    from teatree.core.intake.budget import read_intake_budget
    from teatree.core.intake.concurrency import resolve_intake_concurrency
    from teatree.core.models import UnclaimedIntakeCandidate

    try:
        starved = list(UnclaimedIntakeCandidate.objects.starved())
    except Exception as exc:  # noqa: BLE001 — doctor check must never crash the run
        return crashed_check("Starved-intake", exc)
    if not starved:
        return True
    for row in starved:
        typer.echo(f"WARN  Intake starvation: {row.report()}")
    for overlay in sorted({row.overlay for row in starved}):
        try:
            limit = resolve_intake_concurrency()
            budget = read_intake_budget(overlay, limit)
            typer.echo(
                f"WARN  {overlay} intake: effective concurrency {limit}, "
                f"{budget.in_flight} in-flight slot(s); "
                f"{budget.report()}"
            )
        except Exception as exc:  # noqa: BLE001 — context failure must not hide the starved issues
            typer.echo(f"WARN  {overlay} intake: effective concurrency/in-flight unreadable ({exc.__class__.__name__})")
    typer.echo(
        f"WARN  {len(starved)} issue(s) have been admissible and unclaimed past the threshold. "
        "Intake claims oldest-filed first; inspect the effective concurrency and in-flight "
        "holders before changing the throttle.",
    )
    return False


def _check_drain_lane_starved() -> bool:
    """WARN when reviewing/shipping work is queued, none of it is running, and it has waited.

    The signature of a factory that has stopped moving while every surface reads healthy:
    the worker is busy, the loop ticks, no error is raised — and the queued work that would
    RETIRE a pull request cannot get in behind expensive work that only creates more.
    Advisory: the review lane outside the coding ceiling is what prevents the state, this
    only names it. A read that crashes is a FAIL.
    """
    from teatree.core.factory.drain_starvation import read_drain_lane_state

    try:
        state = read_drain_lane_state()
    except Exception as exc:  # noqa: BLE001 — doctor check must never crash the run
        return crashed_check("Drain-lane starvation", exc)
    if not state.starved:
        return True
    typer.echo(
        f"WARN  {state.report()}. Inspect measured admission inputs and the shared slot bound with `t3 worker status`.",
    )
    return False


def _check_queue_stall() -> bool:
    """FAIL once per admission lane whose queued work has gone unclaimed for a sustained interval.

    The predicate is :func:`teatree.core.factory.queue_stall.read_queue_stalls` over every
    PENDING row. The reason is diagnostic only: missing OTel data cannot hide a stalled
    queue, and a specific brake is never baked into the stall predicate.
    """
    from django.utils import timezone

    from teatree.core.factory.queue_stall import read_queue_stalls, stall_minutes
    from teatree.core.models import Task
    from teatree.core.telemetry.admission import latest_admission_reason

    now = timezone.now()
    minutes = stall_minutes()
    try:
        stalls = read_queue_stalls(Task.objects.filter(status=Task.Status.PENDING), now=now, minutes=minutes)
    except Exception as exc:  # noqa: BLE001 — an unreadable DB is diagnosed by its own doctor gate
        return crashed_check("Queue-stall", exc)
    if not stalls:
        return True

    try:
        reason = latest_admission_reason()
    except Exception:  # noqa: BLE001 — no telemetry must not mask the stalled queue
        reason = None
    explanation = reason or "no recent admission decision recorded"
    for stall in stalls:
        age_minutes = int((now - stall.oldest_created_at).total_seconds() // 60)
        typer.echo(
            f"FAIL  Queue stalled in the {stall.lane} lane: {stall.pending} pending task(s), oldest waiting "
            f"{age_minutes}m, no live claim or run in that lane for at least {minutes}m; "
            f"latest admission decision: {explanation}"
        )
    return False


def _check_merge_brake() -> bool:
    """FAIL when a whole overlay's merge board is stalled."""
    from teatree.core.admission_governor import read_merge_signal
    from teatree.core.models import PullRequest

    try:
        overlays = set(PullRequest.objects.live().values_list("overlay", flat=True).distinct())
        stalled = [(overlay, read_merge_signal(overlay=overlay)) for overlay in sorted(overlays)]
    except Exception as exc:  # noqa: BLE001 — an unreadable probe is not proof of a halt
        return crashed_check("Merge-brake", exc)
    failures = [(overlay, signal) for overlay, signal in stalled if signal.stalled]
    for overlay, signal in failures:
        refs = ", ".join(signal.stuck_refs)
        typer.echo(
            f"FAIL  Issue intake halted by merge brake for {overlay or 'default'}: "
            f"{signal.stuck_prs}/{signal.open_prs} live PRs stuck — {refs}. "
            "Clear or recheck these PRs before claiming new issues."
        )
    return not failures
