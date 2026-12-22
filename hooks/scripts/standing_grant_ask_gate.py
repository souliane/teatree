"""PreToolUse: block-standing-grant-ask — never ask the owner for a sign-off a standing grant holds.

The owner granted standing substrate autonomy and was still asked, per PR, to
approve merges that grant already covers. The decision core is
:mod:`teatree.core.gates.standing_grant_ask_gate` (Django-free phrasing); this
module reads the recorded owner grants covering the merge the question names,
then the configured grant for the overlay the question names — by repo
identity first, the session's overlay as the fallback — and routes the deny
through the ``fail_open_or_deny`` chain. It runs BEFORE the question
mirror, so a loop-driven ask is refused rather than deferred to the owner's Slack.

NEVER-LOCKOUT: a per-call ``[gate-escape:block-standing-grant-ask: <reason>]`` token in the question and a
fail-open on every unreadable grant keep this gate from wedging a session.
"""

import os
import sys
from typing import TYPE_CHECKING

from hooks.scripts.django_bootstrap import bootstrap_teatree_django
from hooks.scripts.gate_result import warn_gate_skipped
from hooks.scripts.managed_repo import teatree_src_on_path
from hooks.scripts.pretooluse_deny import fail_open_or_deny
from hooks.scripts.question_gates import ask_questions

if TYPE_CHECKING:
    from teatree.core.merge.substrate_standing import SubstrateStandingAuthorization

# Alias the bare and ``hooks.scripts.`` names, so a helper patched in a test is the one the router runs.
sys.modules.setdefault("standing_grant_ask_gate", sys.modules[__name__])
sys.modules.setdefault("hooks.scripts.standing_grant_ask_gate", sys.modules[__name__])


def _load_core():  # noqa: ANN202 — returns a lazily-imported handle; annotating would pull the type to module scope
    """Import the decision core, or ``None`` on any failure so the caller fails OPEN."""
    try:
        with teatree_src_on_path():
            from teatree.core.gates import standing_grant_ask_gate as core
    except Exception:  # noqa: BLE001 — a cold env without teatree fails OPEN, never tracebacks.
        return None
    return core


def _question_texts(data: dict) -> list[str]:
    return [str(q.get("question", "")) for q in ask_questions(data)]


def _session_overlay() -> str:
    from teatree.config.discovery import discover_active_overlay

    if named := os.environ.get("T3_OVERLAY_NAME", "").strip():
        return named
    active = discover_active_overlay()
    return active.name if active is not None else ""


def _configured_grant(refs: tuple[str, ...]) -> "tuple[str, SubstrateStandingAuthorization] | None":
    """The overlay the question concerns and its configured grant, or None when it cannot be read."""
    if not bootstrap_teatree_django():
        return None
    try:
        from teatree.core.merge.substrate_standing import configured_substrate_grant, resolve_overlay_by_repo_identity

        overlay = resolve_overlay_by_repo_identity(*refs, fallback=_session_overlay())
        return overlay, configured_substrate_grant(overlay_name=overlay)
    except Exception:  # noqa: BLE001 — crash-proof hook: an unreadable grant fails OPEN, never breaks the call
        return None


def _recorded_grant_citation(refs: tuple[str, ...]) -> str | None:
    """The citation of the recorded owner grant covering a merge of *refs*; None when none does or it is unreadable."""
    if not bootstrap_teatree_django():
        return None
    try:
        from teatree.core.models.owner_grant import OwnerGrant
        from teatree.core.owner_grant_subjects import ref_subjects
        from teatree.hooks.gate_escape import HELD_FILE_GATE

        grant = OwnerGrant.objects.covering(HELD_FILE_GATE, ref_subjects(refs))
    except Exception:  # noqa: BLE001 — crash-proof hook: an unreadable store fails OPEN, never breaks the call
        return None
    return grant.citation() if grant else None


def _deny_reason_for(core, texts: list[str]) -> str | None:  # noqa: ANN001 — duck-typed core handle
    """The refusal for these questions, or None when the gate allows them."""
    finding = core.find_standing_grant_ask(texts)
    if finding is None:
        return None
    refs = core.repo_refs(" ".join(texts))
    if (citation := _recorded_grant_citation(refs)) is not None:
        return core.recorded_grant_deny_reason(finding, citation=citation)
    resolved = _configured_grant(refs)
    if resolved is None:
        warn_gate_skipped("standing-grant-ask", "the overlay's standing substrate grant could not be read")
        return None
    overlay, grant = resolved
    return core.deny_reason(finding, overlay=overlay, delegated_by=grant.delegated_by) if grant else None


def handle_block_standing_grant_ask(data: dict) -> bool:
    """Deny an ``AskUserQuestion`` seeking a substrate-merge sign-off a configured standing grant holds.

    Returns ``True`` (deny emitted) only when the phrasing matches AND the grant
    is configured for the overlay; ``False`` (allow) otherwise, including on
    every resolution failure.
    """
    if data.get("tool_name", "") != "AskUserQuestion":
        return False
    core = _load_core()
    reason = _deny_reason_for(core, _question_texts(data)) if core is not None else None
    return fail_open_or_deny(data, reason, gate_id="block-standing-grant-ask") if reason else False


__all__ = ["handle_block_standing_grant_ask"]
