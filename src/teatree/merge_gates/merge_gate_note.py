"""The one status note per factory merge request: every gate at its head, edited in place."""

import logging
from dataclasses import dataclass

from teatree.core.gates.privacy_gate import format_refusal, scan_outbound_text
from teatree.core.self_forge_identities import declared_identities_for_url
from teatree.forge_client.gitlab_merge_request import GATE_NOTE_MARKER, GitLabMergeRequest
from teatree.forge_writes.quick_actions import neutralize_quick_actions
from teatree.loop.scanners.base import ScanSignal
from teatree.merge_gates.followup_signal import followup_signal
from teatree.merge_gates.merge_gates import MergeGates
from teatree.visibility import stealth

logger = logging.getLogger(__name__)

MARKER = GATE_NOTE_MARKER
_FOOTER = "Approval and the CLEAR come last; approved does not mean mergeable."


@dataclass(frozen=True, slots=True)
class NoteResult:
    outcome: str
    detail: str = ""

    @property
    def landed(self) -> bool:
        return self.outcome in {"note_written", "note_unchanged"}


def render_gate_note(gates: MergeGates, decision: str) -> str:
    rows = [f"- {row.gate}: {row.state}{f' — {row.detail}' if row.detail else ''}" for row in gates.rows]
    items = ["Open items at this head:", *(f"- {item}" for item in gates.items), ""] if gates.items else []
    work = ["Factory work on this ticket:", *(f"- {line}" for line in gates.work), ""] if gates.work else []
    who = ["Who did what:", *(f"- {line}" for line in gates.attribution), ""] if gates.attribution else []
    return "\n".join(
        [
            MARKER,
            f"Merge gates at `{gates.head[:8]}`",
            "",
            *rows,
            "",
            *items,
            *work,
            *who,
            f"Last decision: {decision or 'none'}",
            "",
            _FOOTER,
        ]
    )


def upsert_gate_note(merge_request: GitLabMergeRequest, gates: MergeGates, decision: str) -> NoteResult:
    if stealth(merge_request.url):
        return NoteResult("note_unposted", "stealth posts no factory status note")
    body = neutralize_quick_actions(render_gate_note(gates, decision)).strip()
    refusal = scan_outbound_text(text=body, target_repo=merge_request.slug, forge="gitlab")
    if refusal.refused:
        return NoteResult("note_refused", format_refusal(refusal))
    author = merge_request.current_username()
    if author not in declared_identities_for_url(merge_request.url):
        return NoteResult("note_unposted", f"the credential authors as {author or 'nobody'}, not a declared bot")
    existing = merge_request.gate_note(author)
    if existing is None:
        merge_request.post_note(body)
    elif str(existing.get("body")).strip() != body:
        merge_request.edit_gate_note(int(str(existing["id"])), body)
    else:
        return NoteResult("note_unchanged")
    landed = merge_request.gate_note(author)
    if landed is None or str(landed.get("body")).strip() != body:
        return NoteResult("note_mismatch", "the forge did not keep the note it was given")
    return NoteResult("note_written")


def publish_gate_note(
    merge_request: GitLabMergeRequest, gates: MergeGates, decision: str, *, update_only: bool = False
) -> NoteResult:
    try:
        try:
            return _publish_once(merge_request, gates, decision, update_only=update_only)
        except Exception as failed:
            if not GitLabMergeRequest.is_connection_failure(failed):
                raise
            # Start again at the existing author and marker lookup.
            return _publish_once(merge_request, gates, decision, update_only=update_only)
    except Exception as failed:
        logger.exception("own MR merge: the status note on %s was not written", merge_request.url)
        return NoteResult("note_failed", f"{type(failed).__name__}: {failed}")


def noted(merge_request: GitLabMergeRequest, gates: MergeGates, signal: ScanSignal | None) -> ScanSignal | None:
    """Writes the note for *signal*'s decision; a note that did not land is said on the signal."""
    decision = "" if signal is None else str(signal.payload.get("status", ""))
    note = publish_gate_note(merge_request, gates, decision)
    if note.landed:
        return signal
    if signal is None:
        return followup_signal(note.outcome, merge_request.url, note.detail)
    return ScanSignal(
        kind=signal.kind, summary=f"{signal.summary} ({note.outcome}: {note.detail})", payload=signal.payload
    )


def _publish_once(
    merge_request: GitLabMergeRequest, gates: MergeGates, decision: str, *, update_only: bool
) -> NoteResult:
    if update_only and merge_request.gate_note(merge_request.current_username()) is None:
        return NoteResult("note_unchanged")
    return upsert_gate_note(merge_request, gates, decision)
