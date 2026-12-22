"""Verify an acting phase's result came from a run that could actually act.

The sibling of :mod:`teatree.agents.landing_verification`, one step earlier. That
gate asks whether a commit LANDED; this one asks whether the agent ACTED at all.
The tool stream catches a run that could not act even when its branch moved
or the recorder has no dispatch head. It also separates these two cases:

* **Nothing to do** — a coding task whose change is already upstream. Reaching that
    conclusion requires reading the code, so the run emits tool calls and passes.
* **Could not act** — the agent had no usable tool surface, or stopped before
    touching one. Zero tool calls, and no way to have learned anything.

``None`` is neither: it means the recorder path never observed a tool stream (the
in-session ``record-attempt`` hand-off relays a sub-agent's envelope). "Not
measured" is never "did not act", so it returns no error — the same posture as
:func:`teatree.agents.landing_verification.landing_verification_error` on a ticket
with no checkable worktree.
"""

from teatree.core.modelkit.phases import normalize_phase

#: Phases whose deliverable is a change to the tree. A run on one of these that
#: touched no tool produced its answer without looking at anything.
_ACTION_VERIFIED_PHASES = frozenset({"coding", "debugging"})

_UNVERIFIED_PREFIX = "action_unverified:"


def action_verification_error(phase: str, *, tool_calls: int | None) -> str:
    """Return an ``action_unverified:`` error if an acting run made no tool call, else ``""``.

    Refuses only on a MEASURED zero for an acting phase. A non-acting phase, a
    positive count, and an unmeasured count are all ``""``.
    """
    if normalize_phase(phase) not in _ACTION_VERIFIED_PHASES:
        return ""
    if tool_calls is None or tool_calls > 0:
        return ""
    return (
        f"{_UNVERIFIED_PREFIX} the {phase} run made no tool call — it never read, wrote, or ran anything, "
        "so its result reports work it could not have done"
    )
