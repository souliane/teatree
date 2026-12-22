"""The ``PHASE: escalation_composing`` brief: read one ``EscalationRequest``'s facts, compose, RETURN.

Mirrors ``answering_phase_block.py``'s shape: this phase is shell-denied (it
cannot call ``t3 <overlay> questions record`` itself), so it hands composed
text back through the result envelope and the server-side recorder
(``agents.reactive_envelope_recorders._maybe_record_escalation_card``)
persists it.
"""

from teatree.core.models import EscalationRequest, Task

_RETURN_LINES: tuple[str, ...] = (
    "",
    "RETURN YOUR COMPOSED CARD (this phase has no shell — you cannot call",
    "`t3 <overlay> questions record` yourself; the factory records it from your returned text):",
    "add an `escalation_card` object to your final JSON result:",
    '  "escalation_card": {"question": "<one sentence ending in ?, at most 160 characters>",',
    '                       "why": "<one sentence on why this is being asked, at most 200 characters>"}',
    "Plain English only: no ids, snake_case names, file paths, or commands — the owner reads this",
    "verbatim. The decision kind, the checked facts, the blocker and the options are already fixed",
    "by the situation; compose only the question and the why sentence.",
)


def escalation_composing_phase_lines(task: Task) -> tuple[str, ...]:
    """The ``PHASE: escalation_composing`` block: the bound request's facts, then the return contract."""
    lines = [
        "",
        "PHASE: escalation_composing",
        "Compose an owner question card from these facts — do not invent new ones:",
    ]
    request = EscalationRequest.objects.filter(task=task).first()
    if request is None:
        lines.append("No EscalationRequest is bound to this task; report a summary and stop.")
        return tuple(lines)
    facts = request.facts if isinstance(request.facts, dict) else {}
    lines.extend(f"- Checked: {fact}" for fact in facts.get("checked") or ())
    if blocker := facts.get("blocker"):
        lines.append(f"- Blocker: {blocker}")
    context = request.private_context if isinstance(request.private_context, dict) else {}
    if fallback_why := context.get("fallback_why"):
        lines.append(f"- If you cannot word a better reason, use this as the why sentence: {fallback_why}")
    lines.extend(_RETURN_LINES)
    return tuple(lines)


__all__ = ["escalation_composing_phase_lines"]
