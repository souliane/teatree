"""PreToolUse: block-cron-loop-shell — refuse a cron/wakeup that drives a t3 loop.

The owner session is periodically asked (by its own session-setup prose) to
register the reactive infra slots as harness crons. On a box whose ``t3 worker``
is alive that is pure waste: the worker already drives those cycles, and every
scheduled tick stands down against the worker singleton. The same mistake
recurred three times from a durable memory, so it is enforced here rather than
written down again.

The decision core is :mod:`teatree.core.gates.cron_loop_shell_gate`; this module
supplies the worker-liveness probe, the per-call escape, and
routes the deny through the shared ``fail_open_or_deny`` chain
(self-rescue allowlist + master fail-open + circuit breaker all apply).

NEVER-LOCKOUT: a per-call ``[gate-escape:block-cron-loop-shell: <reason>]`` token (in the scheduled
prompt or a wakeup's reason) and the unconditional fail-open chain keep this gate from wedging a session.
"""

import sys
from typing import TYPE_CHECKING

from hooks.scripts.managed_repo import teatree_src_on_path
from hooks.scripts.pretooluse_deny import fail_open_or_deny

if TYPE_CHECKING:
    from teatree.core.gates.cron_loop_shell_gate import CronLoopShellFinding

# Alias the bare and ``hooks.scripts.`` names, so a helper patched in a test is the one the router runs.
sys.modules.setdefault("cron_loop_shell_gate", sys.modules[__name__])
sys.modules.setdefault("hooks.scripts.cron_loop_shell_gate", sys.modules[__name__])

_SCHEDULING_TOOLS = frozenset({"CronCreate", "ScheduleWakeup"})


def _flock_held() -> bool:
    """Whether a live process holds the worker singleton flock, right now."""
    with teatree_src_on_path():
        from teatree.utils.singleton import WORKER_SINGLETON, flock_is_held

        return bool(flock_is_held(WORKER_SINGLETON))


def _worker_is_alive() -> bool:
    """True iff a worker owns the loop cadence; fails to False so an unprovable probe never blocks."""
    try:
        return _flock_held()
    except Exception:  # noqa: BLE001 — an unresolvable probe must not fabricate a live worker.
        return False


def _load_core():  # noqa: ANN202 — returns a lazily-imported handle; annotating would pull the type to module scope
    """Import the decision core, or ``None`` on any failure so the caller fails OPEN."""
    try:
        with teatree_src_on_path():
            from teatree.core.gates import cron_loop_shell_gate as core
    except Exception:  # noqa: BLE001 — a cold env without teatree fails OPEN, never tracebacks.
        return None
    return core


def _scheduled_text(tool_input: dict) -> str:
    """The scheduled prompt — what the cron/wakeup actually fires."""
    prompt = tool_input.get("prompt", "")
    return prompt if isinstance(prompt, str) else ""


def _finding(core, data: dict) -> "CronLoopShellFinding | None":  # noqa: ANN001 — duck-typed core handle
    """The gate's verdict for this call, or None when it is out of scope or escaped."""
    tool_input = data.get("tool_input", {})
    if not isinstance(tool_input, dict):
        return None
    return core.find_cron_loop_shell(_scheduled_text(tool_input), worker_alive=_worker_is_alive())


def handle_block_cron_loop_shell(data: dict) -> bool:
    """Deny a cron/wakeup that shells a ``t3 loop`` command the worker already drives.

    Returns ``True`` (deny emitted) when the call schedules such a command,
    ``False`` (allow) otherwise. Fails open on every resolution failure.
    """
    if data.get("tool_name", "") not in _SCHEDULING_TOOLS:
        return False
    core = _load_core()
    if core is None:
        return False  # cold env without teatree — fail OPEN, never traceback.
    finding = _finding(core, data)
    if finding is None:
        return False
    return fail_open_or_deny(data, core.deny_reason(finding), gate_id="block-cron-loop-shell")


__all__ = ["handle_block_cron_loop_shell"]
