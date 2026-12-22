"""Records whether a change the path rules cannot judge shows in the application, for the command and the dispatch."""

from dataclasses import dataclass

from teatree.core.evidence.e2e_need import ASSESSMENT_KEY, E2eAssessment, E2eNeed, record_of
from teatree.core.models import Ticket
from teatree.core.models.ticket_checkouts import checkout_heads, checkout_paths
from teatree.core.overlay_loader import get_overlay
from teatree.utils import git
from teatree.utils.git_remote_ops import origin_web_url


class E2eNeedUnassessableError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class E2eNeedOutcome:
    need: E2eNeed
    assessment: E2eAssessment | None = None


def _changes_of(checkouts: list[str]) -> dict[str, str]:
    """Every changed path of the checkouts mapped to its diff against the diff base."""
    changes: dict[str, str] = {}
    for path in checkouts:
        base = git.resolve_diff_base(path)
        for changed in git.changed_files(repo=path, base=base):
            changes[changed] = changes.get(changed, "") + git.path_diff(path, base, changed)
    return changes


def record_e2e_need(ticket: Ticket) -> E2eNeedOutcome:
    """The paths' verdict; an unsure one is put to the overlay's assessor, never runtime frontend code, and recorded."""
    checkouts = checkout_paths(ticket)
    if not checkouts:
        msg = f"ticket {ticket.pk} has no checkout on disk to read a diff from"
        raise E2eNeedUnassessableError(msg)
    overlay = get_overlay(ticket.overlay or None)
    changes = _changes_of(checkouts)
    need = overlay.classify_e2e_need(list(changes))
    if (inputs := ticket.e2e_gate_inputs()) is not None and inputs.frontend:
        return E2eNeedOutcome(E2eNeed.YES)
    if need is not E2eNeed.UNCERTAIN:
        return E2eNeedOutcome(need)
    unsure = {path: diff for path, diff in changes.items() if overlay.classify_e2e_need([path]) is E2eNeed.UNCERTAIN}
    assessment = overlay.assess_e2e_need(unsure, repositories=[origin_web_url(path) for path in checkouts])
    if assessment is None:
        msg = "this overlay has no assessor, so the change needs e2e"
        raise E2eNeedUnassessableError(msg)
    ticket.merge_extra(set_keys={ASSESSMENT_KEY: record_of(assessment, heads=checkout_heads(ticket), files=changes)})
    return E2eNeedOutcome(need, assessment)
