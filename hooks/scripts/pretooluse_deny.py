"""The two ways a ``PreToolUse`` gate refuses a call.

``fail_open_or_deny`` is for the gates that could lock a session out when their detection is wrong: a self-rescue
command (``t3 <overlay> gate <name> disable``, ``db migrate``) always passes it. ``emit_pretooluse_deny`` is for the
gates that keep text from leaving, which never take that way out: relaxing a public leak block is no rescue.

Both end in the one deny envelope, after the audited per-call escape and the repeated-denial breaker had their say.
"""

import contextlib

from hooks.scripts import gate_escape
from hooks.scripts.deny_circuit_breaker import apply_deny_circuit_breaker
from hooks.scripts.gate_decision import record_gate_decision, write_pretooluse_deny
from hooks.scripts.hook_context import current_hook_context
from hooks.scripts.managed_repo import teatree_src_on_path
from hooks.scripts.subagent_hint import suppress_self_auth_hint_for_subagent


def emit_pretooluse_deny(reason: str, *, gate_id: str | None = None) -> bool:
    """Emit the nested deny envelope and record the circuit breaker's decision."""
    context = current_hook_context()
    if gate_id and gate_escape.escape_allows(context[1], gate_id):
        record_gate_decision(reason, decision="escape", gate_id=gate_id, context=context)
        return False
    decision = apply_deny_circuit_breaker(reason, gate_id=gate_id)
    if decision.allow:
        record_gate_decision(reason, decision="override", gate_id=gate_id, context=current_hook_context())
        return False
    # Hide self-authorization hints for human-only or never-escapable gates; audited gates keep theirs.
    reason_out = suppress_self_auth_hint_for_subagent(decision.reason, current_hook_context()[1], gate_id)
    return write_pretooluse_deny(reason_out + gate_escape.refusal_note(), gate_id=gate_id, context=context)


def _is_self_rescue(command: str) -> bool:
    """True iff ``command``'s first segment is an always-allowed self-rescue command.

    Fails CLOSED to "not a rescue" (return ``False``) on any import/resolution
    error so a broken environment cannot fabricate a rescue verdict that
    bypasses a gate.
    """
    if not command:
        return False
    try:
        with teatree_src_on_path():
            from teatree.hooks import self_rescue

            return bool(self_rescue.is_self_rescue(command))
    except Exception:  # noqa: BLE001 — crash-proof hook: any failure degrades silently, never breaks the tool call
        return False


def fail_open_or_deny(data: dict, reason: str, *, gate_id: str | None = None) -> bool:
    """Deny with ``reason`` unless the call is a self-rescue command.

    The single chokepoint every OVER-DENY gate routes its deny through. A
    self-rescue command is always allowed; otherwise the deny is emitted.
    Returns ``True`` (deny emitted) or ``False`` (allow), so callers
    ``return fail_open_or_deny(...)``.
    ``gate_id`` stamps the optional non-privacy gate marker on the deny output.

    NEVER call this from the PUBLIC-egress leak path — that path stays
    fail-closed (see the module note above).
    """
    # A raising resolver must NEVER relax a gate: the suppression falls through to the deny.
    allow = False
    with contextlib.suppress(Exception):
        command = data.get("tool_input", {}).get("command", "") if data.get("tool_name") == "Bash" else ""
        allow = _is_self_rescue(command)
    if allow:
        record_gate_decision(reason, decision="override", gate_id=gate_id, context=(current_hook_context()[0], data))
        return False
    return emit_pretooluse_deny(reason, gate_id=gate_id)
