"""Records a question the session may not ask in place as a durable ``DeferredQuestion`` row."""

import json

from hooks.scripts.django_bootstrap import bootstrap_teatree_django
from hooks.scripts.question_gates import (
    _first_question,
    _options_hash,
    denied_question_dedupe_key,
    denied_question_row_marker,
)

_ATTENDED_QUESTION_MARKER_PREFIX = "attended-question:"


def harness_run_id(data: dict) -> str:
    """Harness run id when the payload exposes one; empty when it names no run.

    The (session, run) pair scopes the generation cursor and what a newer question may supersede; empty rather
    than the session id, whose fallback widened that scope to the session's whole backlog.
    """
    for key in ("run_id", "agent_run_id", "tool_use_id"):
        value = str(data.get(key, "")).strip()
        if value:
            return value
    return ""


def capture_and_defer_question(data: dict, *, dedupe: bool = False, preserve_owner_cards: bool = False) -> int | None:
    """Record the loop-driven deny arm's durable ``DeferredQuestion``.

    It supersedes only the pending rows :meth:`DeferredQuestion.supersedable` still
    allows — never one already delivered to Slack — and records the row internal.
    Returns the row id, or ``None`` when teatree is unavailable or there is nothing to
    record — fails open, so the in-client modal renders.

    *dedupe* makes the row itself the idempotency record: a harness retry returns the
    live row rather than superseding it into a twin ``live_for_reply`` cannot bind,
    which silently drops the operator's Slack answer.
    """
    if not bootstrap_teatree_django():
        return None
    try:
        from teatree.core.models.deferred_question import DeferredQuestion
    except Exception:  # noqa: BLE001 — crash-proof hook: any failure degrades silently, never breaks the tool call
        return None
    first = _first_question(data)
    question_text = str(first.get("question", "")).strip()
    if not question_text:
        return None
    options = first.get("options", []) if isinstance(first.get("options"), list) else []
    session_id = str(data.get("session_id", "")).strip()
    run_id = harness_run_id(data)
    identity = f"{session_id}:{run_id}:{data.get('tool_use_id', '')}" if preserve_owner_cards else session_id
    marker = denied_question_row_marker(identity, denied_question_dedupe_key(first)) if dedupe else ""
    if preserve_owner_cards:
        marker = f"{_ATTENDED_QUESTION_MARKER_PREFIX}{marker}"[:64]
    try:
        row = DeferredQuestion.pending().filter(dedupe_marker=marker).first() if marker else None
        generation = DeferredQuestion.next_generation(session_id=session_id, run_id=run_id)
        if row is None:
            audience = (
                DeferredQuestion.Audience.INTERNAL if preserve_owner_cards else DeferredQuestion.Audience.ADMIN_QUESTION
            )
            superseded = DeferredQuestion.supersedable(session_id=session_id, run_id=run_id, audience=audience)
            if preserve_owner_cards:
                # Only this producer's own pending native calls may be retired. The same
                # session/run can also contain unrelated owner cards and health facts.
                superseded = superseded.filter(dedupe_marker__startswith=_ATTENDED_QUESTION_MARKER_PREFIX).exclude(
                    tool_use_id=""
                )
            for prior in superseded:
                prior.mark_stale("superseded by newer question")
            row = DeferredQuestion.record(
                question_text,
                options_json=json.dumps(options) if options else "",
                session_id=session_id,
                tool_use_id=str(data.get("tool_use_id", "")),
                options_hash=_options_hash(options),
                generation=generation,
                run_id=run_id,
                dedupe_marker=marker,
            )
    except Exception:  # noqa: BLE001 — crash-proof hook: any failure degrades silently, never breaks the tool call
        return None
    return int(row.pk)
