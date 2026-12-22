"""Self-heal detector for a ``worker_quiescing`` gate no deploy can still explain.

Quiescing is a STEP in a sequence that ends in a restart, never a decision on its own:
the deploy script's stage-2 drain sets the gate and its stage-7 ``resume_admission``
clears it on the fresh worker. A deploy killed in between — an SSH session torn down
mid-drain, then SIGKILLed past any trap — leaves it ON, after which the claim path admits
ZERO new work while already-claimed tasks run to completion, loops keep ticking green and
``t3 worker status`` reports RUNNING. The outage is visible only by reading the flag.

The gate's own age bounds the deploy that could have set it, so aged past that budget
there is nothing left to explain it. The budget is summed from the deploy's own per-stage
timeouts rather than restated, so raising one on the box cannot turn a slower-but-legal
convergence into a false outage.

Reporting that is not enough: this is the one class here that halts ALL admission,
and it was the only one that waited for a human. So a strand whose convergence is PROVABLY
gone is cleared — the same ``set_worker_quiescing(value=False)`` write ``resume_admission``
would have done, verified by re-read. Deadness is established from liveness
(:mod:`~teatree.cli.doctor.deploy_liveness`), never from age alone: what the venue cannot
establish it refuses, falling back to the hard FAIL. Clearing this gate cannot admit work
onto a mismatched control DB — the two schema directions are separate terms of the same
``claim_admission_block_reason`` composition and are untouched.
"""

import os
from itertools import starmap

import typer

from teatree.cli.doctor.crashed_check import crashed_check
from teatree.cli.doctor.deploy_liveness import DeployLiveness, probe_deploy_liveness
from teatree.config.setting_registries import env_pin
from teatree.loop.drain import (
    DEFAULT_DRAIN_TIMEOUT_SECONDS,
    QUIESCING_SETTING,
    QuiesceStatus,
    clear_observed_drain,
    quiesce_status,
)

#: The stage that SETS the gate. Every later one needs ``deploy.sh`` still alive, so once
#: liveness proves it is not, this is the only stage that could have been legitimately in
#: flight — which is what makes its own timeout the floor for a proven-dead repair.
_DRAIN_STAGE: tuple[str, int] = ("FACTORY_DRAIN_TIMEOUT", DEFAULT_DRAIN_TIMEOUT_SECONDS)
#: Every BOUNDED stage the deploy script runs between the drain that sets the gate
#: and the ``resume_admission`` that clears it, as ``(env var, deploy.sh default)``. The
#: staged convergence runs them SERIALLY inside one gate-ON window: the stage-4
#: drain re-dates the gate only when init's clear actually landed, so the honest bound
#: measures from stage 2. Budgeting the drain alone reported a convergence still inside
#: its own init wait as a dead one — and this finding is not deploy-sensitive in
#: The watchdog, so it paged on sight, mid-update.
_DEPLOY_STAGE_BUDGETS: tuple[tuple[str, int], ...] = (
    _DRAIN_STAGE,
    ("FACTORY_INIT_WAIT_TIMEOUT", 1800),
    ("FACTORY_ADMIN_SWAP_BUDGET", 300),
    ("FACTORY_RESUME_TIMEOUT", 300),
)
#: Slack for the convergence's UNTIMED steps — one `up -d --no-deps` per stage, plus any
#: image pull they trigger. Bounded on purpose: the sum has to stay finite, or a genuinely
#: stranded gate never reddens.
_UNTIMED_STAGE_SLACK_SECONDS = 600


def _stage_budget(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw.isdigit() else default


def quiescing_deploy_budget_seconds() -> int:
    """The widest window in which a set ``worker_quiescing`` is still a live deploy."""
    staged = sum(starmap(_stage_budget, _DEPLOY_STAGE_BUDGETS))
    return staged + _UNTIMED_STAGE_SLACK_SECONDS


def quiescing_repair_floor_seconds() -> int:
    """The age past which a PROVABLY dead convergence authorises the clear.

    Shorter than the full budget, because waiting out stages of a deploy that is not
    running keeps the factory stalled for nothing. Not zero, because this is also the
    window a deliberate operator pause gets before the doctor undoes it.
    """
    return _stage_budget(*_DRAIN_STAGE) + _UNTIMED_STAGE_SLACK_SECONDS


def _is_stranded(age: float | None, liveness: DeployLiveness) -> bool:
    """True when nothing left on this box can explain the gate still being ON."""
    if age is None or age >= quiescing_deploy_budget_seconds():
        return True
    return liveness is DeployLiveness.GONE and age >= quiescing_repair_floor_seconds()


def _repair_authorised(liveness: DeployLiveness) -> bool:
    """Only proven deadness authorises the clear — an unprobeable venue reports instead.

    Called only once :func:`_is_stranded` already holds, and every path there already
    satisfies ``age is None or age >= quiescing_repair_floor_seconds()`` (the budget it
    compares against is bounded below by the floor by construction) — so once liveness
    proves GONE, authorisation follows immediately; the age argument that check needed is
    not needed here.
    """
    return liveness is DeployLiveness.GONE


def _clear_the_gate(status: QuiesceStatus) -> str:
    """Return a refusal reason unless the observed gate cleared and admission resumed."""
    from teatree.config.resolution import worker_is_quiescing

    try:
        if not clear_observed_drain(status):
            return "the observed drain changed or has no writable setting"
        still_on = worker_is_quiescing()
    except Exception as exc:  # noqa: BLE001 — the strand outlives the failure, so it must still report
        return f"no deploy can still explain it, but clearing it raised {exc.__class__.__name__}: {exc}"
    if still_on:
        return "no deploy can still explain it and clearing it did not take — an env or file layer outranks it"
    return ""


def _why_not_cleared(liveness: DeployLiveness) -> str:
    if liveness is DeployLiveness.LIVE:
        return (
            "past the window any deploy could explain, yet a convergence still looks live here, so it was NOT cleared"
        )
    return (
        "no deploy can still explain it, but this venue cannot see whether one is still running, so it was NOT cleared"
    )


def _warn_on_runs_that_did_not_checkpoint(status: QuiesceStatus) -> None:
    """A run still CLAIMED past the drain stage missed its heartbeat checkpoint; the deploy will contain it."""
    drain_stage = _stage_budget(*_DRAIN_STAGE)
    age = status.age_seconds or 0.0
    if not status.in_flight or age < drain_stage:
        return
    pks = ", ".join(str(pk) for pk in status.in_flight)
    typer.echo(
        f"WARN  worker_quiescing has stood {age / 60:.0f} min, past the {drain_stage}s drain "
        f"stage, and task(s) {pks} are still CLAIMED — they did not checkpoint at their heartbeat, so the deploy "
        "contains them and they re-queue when their lease lapses."
    )


def check_stranded_quiescing_gate() -> bool:
    """AUTO-REPAIR (not just FAIL) a ``worker_quiescing`` gate no deploy explains."""
    try:
        status = quiesce_status()
        if status is None:
            return True
        age = status.age_seconds
        liveness = probe_deploy_liveness()
        if not _is_stranded(age, liveness):
            _warn_on_runs_that_did_not_checkpoint(status)
            return True
        blocked = _clear_the_gate(status) if _repair_authorised(liveness) else _why_not_cleared(liveness)
        if blocked:
            current = quiesce_status()
            if current is None or current.stored_row != status.stored_row:
                return True
    except Exception as exc:  # noqa: BLE001 — a self-heal probe must never crash the doctor run
        return crashed_check("Stranded-quiescing", exc)
    since = f"set {age / 60:.0f} min ago" if age is not None else "set outside the config store, so undateable"
    if not blocked:
        typer.echo(
            f"WARN  Auto-cleared worker_quiescing ({since}) — the convergence that set it is "
            f"provably gone, and the claim path was admitting ZERO new work. Admission resumed."
        )
        return True
    pin = env_pin(QUIESCING_SETTING)
    remedy = (
        f"clear the worker environment override {pin}"
        if pin
        else "`t3 <overlay> config_setting set worker_quiescing false`"
    )
    typer.echo(
        f"FAIL  worker_quiescing is ON and {since} — {blocked} automatically, and the claim path is "
        f"admitting ZERO new work. To resume admission, {remedy}."
    )
    return False


__all__ = [
    "check_stranded_quiescing_gate",
    "quiescing_deploy_budget_seconds",
    "quiescing_repair_floor_seconds",
]
