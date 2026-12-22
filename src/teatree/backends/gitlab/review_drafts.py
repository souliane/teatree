"""Read and validate the authenticated reviewer's draft queue."""

from typing import TYPE_CHECKING, Protocol

from teatree.core.modelkit.gate_verdict import guarded_read

if TYPE_CHECKING:
    from teatree.types import RawAPIDict


class PaginatedRead(Protocol):
    def __call__(self, endpoint: str, *, require_list: bool = False) -> list["RawAPIDict"]: ...


def read_draft_notes(read: "PaginatedRead", encoded_repo: str, mr: int) -> list["RawAPIDict"] | None:
    endpoint = f"projects/{encoded_repo}/merge_requests/{mr}/draft_notes?per_page=100"
    outcome = guarded_read(f"the draft notes on MR !{mr}", lambda: read(endpoint, require_list=True), neutral=None)
    notes = outcome.value
    if isinstance(notes, list) and all(isinstance(note, dict) for note in notes):
        return notes
    return None


def pending_review_drafts(read: "PaginatedRead", encoded_repo: str, mr: int) -> str:
    drafts = read_draft_notes(read, encoded_repo, mr)
    if drafts is None:
        return f"Refusing to approve !{mr}: could not read draft notes."
    if drafts:
        return f"Refusing to approve !{mr}: publish or remove all draft notes first."
    return ""
