"""Consult the admission governor on an interactive ``Agent``/``Task`` dispatch.

``decide_admission`` is described as "one chokepoint every dispatcher asks" and
had exactly two callers, both factory lanes. Nothing on the INTERACTIVE path
asked: an orchestrator session dispatching through the harness ``Agent``/``Task``
tool was admitted with no ceiling, no load brake and no per-agent test-worker
budget, so the governor governed the headless population while the agent
population on the box is the SUM of both.

The dispatch interception point already existed — this module supplies the
admission DECISION on it. There is exactly ONE such point, the ``Agent``/``Task``
``PreToolUse`` matcher: the task-LIST tools bypass ``PreToolUse``, but
their ``TaskCreated`` event has ONE producer — the ``TaskCreate`` tool body — so
no dispatch reaches it, a todo puts no agent on the box, and the governor has
nothing to admit or brake there.

The verdict itself lives in :mod:`teatree.core.dispatch_admission`, so all three
lanes route through the one pure decision function and can never diverge.

An ADMITTED dispatch also takes a durable seat, because it creates no
``Task`` row and so was invisible to the very ceiling it had just cleared — a
burst of them each read the same live count and every one passed.
The seat's ordinary end is the ``dispatch_seat_release`` sibling, on ``SubagentStop``.

NEVER-LOCKOUT: the deny routes through the shared
``fail_open_or_deny`` chokepoint, so the always-allowed
self-rescue commands relax it;
a per-call ``[gate-escape:dispatch_admission: <reason>]`` token in the dispatch prompt allows one
call (an empty reason does not); and an unbootstrappable Django, an unimportable
``teatree`` and an ORM failure all fail OPEN as a ``GateSkipped`` announced as SKIPPED, never as
a measured admit. Any other error reaches the router's crash boundary, which allows.

Cold-import safe: the module top imports only stdlib plus the already-extracted
``django_bootstrap``, ``gate_result`` and ``orchestration_boundary_signals`` siblings
— never Django / ``teatree.core``.
"""

import sys

from hooks.scripts.django_bootstrap import orm_failures
from hooks.scripts.gate_result import GateSkipped, announce_cannot_evaluate
from hooks.scripts.orchestration_boundary_signals import DISPATCH_TOOLS, call_is_from_subagent
from hooks.scripts.pretooluse_deny import fail_open_or_deny

# Alias the bare and ``hooks.scripts.`` names, so a helper patched in a test is the one the router runs.
sys.modules.setdefault("dispatch_admission_gate", sys.modules[__name__])
sys.modules.setdefault("hooks.scripts.dispatch_admission_gate", sys.modules[__name__])


def _block_message(reason: str) -> str:
    return (
        "[admission-governor] Dispatch DENIED — the governor is braking: "
        f"{reason}.\n"
        "An interactive dispatch adds to the SAME box the factory lanes run on, so it is "
        "governed by the same governor. Wait for the brake to release "
        "(the load watermark has hysteresis, so it re-admits under the lower one), or add an "
        "explicit `[gate-escape:dispatch_admission: <reason>]` marker to the dispatch for a genuine "
        "must-run-now dispatch."
    )


def _denied_reason(*, apply_ceiling: bool, session_id: str = "") -> str | GateSkipped | None:
    """The governor's DENY reason for one more dispatch; ``None`` is a MEASURED admit.

    ``GateSkipped`` when ``teatree`` / Django cannot be bootstrapped — the live hook is a bare
    ``python3`` subprocess with no such guarantee — so "could not measure" never reads as "admit".
    """
    from hooks.scripts.django_bootstrap import bootstrap_teatree_django

    if not bootstrap_teatree_django():
        return GateSkipped(reason="the hook interpreter cannot read the ORM control DB")
    from teatree.core.dispatch_admission import dispatch_admission_denied_reason

    return dispatch_admission_denied_reason(apply_ceiling=apply_ceiling, session_id=session_id)


def _session_of(data: dict) -> str:
    return str(data.get("session_id") or "").strip()


def handle_dispatch_admission(data: dict) -> bool:
    """Deny an ``Agent``/``Task`` dispatch the admission governor refuses.

    A sub-agent's onward dispatch skips the CEILING — its own lane already
    admitted it, and its own claim is counted in that ceiling, so re-clamping it
    would deadlock it against itself. The BRAKES still apply there: box
    saturation is real whoever dispatched.

    An ADMITTED dispatch takes a durable seat under its session — the
    dispatch creates no ``Task`` row, so without one the next dispatch in the
    same burst reads a live count that cannot see it.
    """
    try:
        if data.get("tool_name") not in DISPATCH_TOOLS:
            return False
        outcome = _denied_reason(apply_ceiling=not call_is_from_subagent(data), session_id=_session_of(data))
    except orm_failures() as exc:
        skipped = GateSkipped(reason=f"the ORM probe failed ({type(exc).__name__}: {exc})")
        return announce_cannot_evaluate("dispatch admission", skipped)
    if isinstance(outcome, GateSkipped):
        return announce_cannot_evaluate("dispatch admission", outcome)
    if outcome is None:
        return False
    return fail_open_or_deny(data, _block_message(outcome), gate_id="dispatch_admission")
