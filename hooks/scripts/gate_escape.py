"""Audit an inline gate escape through the control-plane CLI before allowing a call."""

import contextlib
import json
import sys
from pathlib import Path

from hooks.scripts import gate_escape_deferred
from hooks.scripts.credential_redaction import redact_credentials
from hooks.scripts.foreign_branch_push_git import git_probe
from hooks.scripts.hook_budget import NO_TIME_LEFT, remaining_timeout_s
from hooks.scripts.managed_repo import teatree_src_on_path
from hooks.scripts.t3_invocation import NoTimeLeft, TimeoutExpired, run_t3, t3_argv, venue_fault

_NOT_A_REPOSITORY_EXIT_CODE = 128
_NO_REPOSITORY_MESSAGES = ("not a git repository", "gitfile does not point to a valid repository")
# An audit that times out or prints nothing readable is spooled and replayed for these gates instead of refusing.
DEFERRED_AUDIT_GATES = frozenset({"unapprovable_author_create"})
CARDED_GATE = "gate_bypass"
CARD_REASON = "the hook held this call and asks the admin about it"
_refusals: list[str] = []


def _head(cwd: str) -> str:
    result = git_probe(cwd, "rev-parse", "HEAD", timeout=2.0)
    if result.ok:
        return result.out
    if result.code == _NOT_A_REPOSITORY_EXIT_CODE and any(message in result.err for message in _NO_REPOSITORY_MESSAGES):
        return ""
    message = "the gate escape head could not be read"
    raise OSError(message)


def _subject(data: dict) -> str:
    tool_input = data.get("tool_input")
    if isinstance(tool_input, dict):
        for key in ("file_path", "path"):
            if isinstance(path := tool_input.get(key), str) and path:
                return str(Path(path).resolve())
    return str(data.get("cwd") or "")


def _refused(gate_id: str, cause: str) -> bool:
    _refusals.append(cause)
    sys.stderr.write(f"Gate {gate_id} escape refused: {cause}.\n")
    return False


def _audit_request(data: dict, gate_id: str, turn_text: str | None) -> dict[str, str] | str | None:
    """The scope to audit, the cause it is refused, or ``None`` when the call carries no token for *gate_id*."""
    with teatree_src_on_path():
        from teatree.hooks.gate_escape import (
            EscapePolicy,
            find_escape,
            find_grant_alias_escape,
            grant_id_in,
            grantable,
            policy_for,
            pressure_refusal,
        )

        value = turn_text if turn_text is not None else data.get("tool_input", {})
        reason = find_escape(value, gate_id) or find_grant_alias_escape(value, gate_id)
        if reason is None:
            return None
        if grant_id_in(reason) is not None:
            if not grantable(gate_id):
                return "no recorded owner grant passes this gate"
            if (carve_out := _carve_out(value)) is not None:
                return carve_out
        elif policy_for(gate_id) is EscapePolicy.NEVER:
            return "this gate never accepts an escape"
        elif (pressure := pressure_refusal(gate_id, reason)) is not None:
            return pressure
        return _scope_payload(data, gate_id, reason, value, turn_text)


def _scope_payload(data: dict, gate_id: str, reason: str, value: object, turn_text: str | None) -> dict[str, str] | str:
    with teatree_src_on_path():
        from teatree.hooks.gate_escape import action_digest, action_excerpt

        session_id = data.get("session_id")
        cwd = data.get("cwd")
        if not isinstance(session_id, str) or not session_id or not isinstance(cwd, str) or not cwd:
            return "the hook payload has no session id or working directory"
        return {
            "gate": gate_id,
            "reason": reason,
            "actor": str(data.get("agent_id") or f"agent:{session_id}"),
            "subject": _subject(data),
            "head": _head(cwd),
            "action_digest": action_digest(
                str(data.get("tool_name") or ("Stop" if turn_text is not None else "")), value
            ),
            "session_id": session_id,
            "call_id": str(data.get("tool_use_id") or ""),
            "excerpt": redact_credentials(action_excerpt(value)),
        }


def _action_text(value: object) -> str:
    return str(value.get("command") or json.dumps(value, default=str)) if isinstance(value, dict) else str(value)


def _carve_out(value: object) -> str | None:
    """Why no recorded owner grant passes this action, however the grant is named; ``None`` when it may."""
    with teatree_src_on_path():
        from teatree.hooks.gate_escape import strip_escape
        from teatree.hooks.grant_carve_out import carve_out_reason

        return carve_out_reason(strip_escape(_action_text(value)))


def _grant_passes(data: dict, gate_id: str, turn_text: str | None) -> bool:
    """Whether a recorded owner grant covers *gate_id* for this action; the use row and its citation are the audit."""
    with teatree_src_on_path():
        from teatree.hooks.gate_escape import grantable

        value = turn_text if turn_text is not None else data.get("tool_input", {})
        if not grantable(gate_id) or _carve_out(value) is not None:
            return False
        request = _scope_payload(data, gate_id, "owner grant", value, turn_text)
    argv = t3_argv("tool", "owner-grant")
    if isinstance(request, str) or argv is None:
        return False
    result = run_t3(argv, timeout=20, stdin_text=json.dumps(request), budget=remaining_timeout_s)
    verdict = json.loads(result.stdout) if result.stdout.strip() else {}
    if result.returncode != 0 or verdict.get("allowed") is not True:
        return False
    sys.stderr.write(f"Gate {gate_id} passed on {verdict.get('citation', 'a recorded owner grant')}.\n")
    return True


def _carded(data: dict, gate_id: str, turn_text: str | None) -> bool:
    """One card to the admin for a held write of a setting they decide; their approval passes exactly that call once."""
    tool_input = data.get("tool_input")
    if gate_id != CARDED_GATE or turn_text is not None or not isinstance(tool_input, dict):
        return False
    with teatree_src_on_path():
        from teatree.hooks.gate_bypass_detect import owner_setting_key

        if not owner_setting_key(str(data.get("tool_name") or ""), tool_input):
            return False
    request = _scope_payload(data, gate_id, CARD_REASON, tool_input, turn_text)
    return not isinstance(request, str) and _verdict(request)[0] is True


def refusal_note() -> str:
    return f" The escape was refused: {_refusals[-1]}." if _refusals else ""


def _verdict(request: dict[str, str]) -> tuple[bool | None, str]:
    """Whether the audit allowed the escape and, if not, why; ``None`` when it returned no verdict at all."""
    argv = t3_argv("tool", "gate-escape")
    if argv is None:
        return False, "t3 is not on PATH, so the audit cannot be written"
    try:
        result = run_t3(argv, timeout=20, stdin_text=json.dumps(request), budget=remaining_timeout_s)
        verdict = json.loads(result.stdout) if result.stdout.strip() else {}
    except NoTimeLeft:
        return None, NO_TIME_LEFT
    except TimeoutExpired:
        return None, "the audit call timed out"
    except ValueError:
        return None, "the audit printed no readable verdict"
    if result.returncode == 0 and verdict.get("allowed") is True:
        return True, ""
    fault = venue_fault(result.returncode, result.stderr)
    allowed = False if fault or verdict.get("allowed") is False else None
    return allowed, str(verdict.get("reason") or fault or f"the audit returned no verdict (exit {result.returncode})")


def _defer(gate_id: str, request: dict[str, str], cause: str) -> bool:
    try:
        spooled = gate_escape_deferred.spool(request)
    except OSError as exc:
        return _refused(gate_id, f"{cause}, and the audit could not be spooled ({exc})")
    with contextlib.suppress(OSError):
        gate_escape_deferred.spawn_replay(spooled)
    sys.stderr.write(f"Gate {gate_id} escape allowed, audit deferred: {cause}.\n")
    return True


def escape_allows(data: dict, gate_id: str, *, turn_text: str | None = None) -> bool:
    _refusals.clear()
    try:
        request = _audit_request(data, gate_id, turn_text)
        if request is None:
            return _grant_passes(data, gate_id, turn_text) or _carded(data, gate_id, turn_text)
        if isinstance(request, str):
            return _refused(gate_id, request)
        allowed, cause = _verdict(request)
        if allowed is None and gate_id in DEFERRED_AUDIT_GATES:
            return _defer(gate_id, request, cause)
        if not allowed:
            return _refused(gate_id, cause)
    except Exception as exc:  # noqa: BLE001 — an unrecorded escape never suppresses a deny
        return _refused(gate_id, type(exc).__name__)
    sys.stderr.write(f"Gate {gate_id} escape recorded for this action.\n")
    return True
