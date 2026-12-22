"""Refuse a harness cron/wakeup that shells a ``t3 loop`` command the worker owns.

Such a cron is a no-op on every tick, because the live ``t3 worker`` already holds the
singleton those cycles stand down against.

Two distinct shapes, and only one of them is conditional:

*   **tick** — ``t3 loops tick --loop <name>``. There is no cron
    plane, so a cron driving a per-loop tick is always wrong; the worker drives every enabled ``Loop`` row.
*   **reactive** — ``t3 loop <slot> run``. The ``run`` verbs are removed and the worker
    chains drive these cycles, so this shape is refused only while a worker holds the singleton.

This module is the pure, Django-free decision core; the thin PreToolUse hook
(``hooks/scripts/cron_loop_shell_gate.py``) supplies the worker-liveness probe
and the deny emission.
"""

import re
from dataclasses import dataclass

# Vendored so this decision core stays Django-free; the parity test in
# ``tests/teatree_core/gates/test_cron_loop_shell_gate.py`` pins these against
# ``teatree.core.loop_lease_manager.INFRA_SLOTS`` so a rename cannot drift.
REACTIVE_RUN_SLOTS: tuple[str, ...] = ("slack-answer", "self-improve", "drain-queue")

_TICK_RE = re.compile(r"\bt3 loops? tick\b(?:\s+--loop\s+\S+)?")
_REACTIVE_RE = re.compile(rf"\bt3 loop (?:{'|'.join(REACTIVE_RUN_SLOTS)}) run\b")
TICK = "tick"
REACTIVE = "reactive"


@dataclass(frozen=True, slots=True)
class CronLoopShellFinding:
    """One cron/wakeup prompt that shells a ``t3 loop`` command the worker owns."""

    command: str
    shape: str
    worker_alive: bool


def find_cron_loop_shell(prompt: str, *, worker_alive: bool) -> CronLoopShellFinding | None:
    """Return a finding iff *prompt* schedules a loop command the worker owns, else None.

    The tick shape fires unconditionally; the reactive shape fires only while a
    worker is alive, so a genuine pre-flip / worker-down box can still register
    the reactive slots the session is the only driver for.
    """
    if not prompt:
        return None
    if tick := _TICK_RE.search(prompt):
        return CronLoopShellFinding(command=tick.group(0), shape=TICK, worker_alive=worker_alive)
    reactive = _REACTIVE_RE.search(prompt)
    if reactive is None or not worker_alive:
        return None
    return CronLoopShellFinding(command=reactive.group(0), shape=REACTIVE, worker_alive=worker_alive)


def deny_reason(finding: CronLoopShellFinding) -> str:
    """The operator-facing refusal: what was scheduled, why it is a no-op, and the normal way."""
    if finding.shape == TICK:
        why = (
            "the singleton `t3 worker` owns the per-loop tick cadence and there is no cron plane, so this cron "
            "only ever wastes a subprocess."
        )
        remedy = (
            "Enable the loop through the active preset (`t3 loop preset use <preset>`) "
            "and check the worker with `t3 worker status`."
        )
    else:
        why = (
            "a live `t3 worker` holds the worker singleton and drives this cycle as its own chain; "
            "the `run` verb this prompt names was removed, so a scheduled run can only fail."
        )
        remedy = "Check `t3 worker status`; the worker already drives it."
    return (
        f"BLOCKED: this cron/wakeup shells `{finding.command}` — {why} {remedy} "
        "Override this one call with a `[gate-escape:block-cron-loop-shell: <reason>]` token in the prompt."
    )


__all__ = [
    "REACTIVE",
    "REACTIVE_RUN_SLOTS",
    "TICK",
    "CronLoopShellFinding",
    "deny_reason",
    "find_cron_loop_shell",
]
