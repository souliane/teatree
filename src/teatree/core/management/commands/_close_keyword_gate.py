"""Pre-push gate: reject auto-close keywords for overlays that forbid them.

Some overlays manage issue closure through the forge's linked-items API,
not through ``Closes #N`` / ``Fixes #N`` / ``Resolves #N`` auto-close
trailers. A trailer that slips into an MR description or a commit
body auto-closes the referenced issue the instant the MR merges, which then
fires the "ticket closed" cleanup in followup and breaks the lifecycle FSM.

This gate is overlay-scoped: it only enforces when the active overlay sets
``config.forbid_close_keywords``. teatree's own overlay leaves it at the
``False`` default, so teatree PRs that legitimately use ``Closes #N`` are
unaffected. It scans both the proposed MR description and every commit body
on the branch, and raises ``SystemExit`` with the offending line + suggested
rewrite when an auto-close keyword is found.

Detection uses ``teatree.utils.close_keywords.CLOSING_REFERENCE_RE`` — the single
source of truth shared with ``sanitize_close_keywords`` so the gate and the
auto-rewrite stay in lockstep, including the colon form GitLab auto-closes.
"""

from teatree.core.models import Ticket, Worktree
from teatree.core.overlay_loader import get_overlay
from teatree.utils import git
from teatree.utils.close_keywords import CLOSING_REFERENCE_RE
from teatree.utils.git_default_branch import default_branch_or_empty
from teatree.utils.run import CommandFailedError


def _offending_lines(text: str) -> list[str]:
    """Return each line of *text* that carries a forbidden auto-close keyword."""
    return [line.strip() for line in text.splitlines() if CLOSING_REFERENCE_RE.search(line)]


def _suggest_rewrite(line: str) -> str:
    """Rewrite the keyword to the allowlisted ``Relates to`` form."""
    return CLOSING_REFERENCE_RE.sub(lambda m: f"Relates to {m.group('ref')}", line)


def _scan_sources(worktree: Worktree) -> list[str]:
    """Raw author-intent text to scan: the MR description + every commit body.

    The MR description is *derived from* the branch's own commits
    (see ``ship_text``), so their raw messages are the proposed
    description's source. They are scanned RAW — before ``sanitize_close_keywords``
    rewrites it — because that rewrite would otherwise mask the very trailer
    this gate must reject. A git failure (no real repo, base undetectable,
    detached HEAD) is *unverifiable*: skip that source rather than block on
    an unknown.
    """
    repo = worktree.checkout_path
    branch = worktree.branch
    if not repo or not branch:
        return []
    sources: list[str] = []
    default = default_branch_or_empty(repo)
    try:
        subject, body = git.last_commit_message(repo=repo)
        sources.append(f"{subject}\n\n{body}" if body else subject)
        if default:
            sources.extend(git.commit_messages(repo=repo, range_spec=f"origin/{default}..{branch}"))
    except (CommandFailedError, RuntimeError, ValueError):
        return sources
    return sources


def run_close_keyword_gate(ticket: Ticket, worktree: Worktree) -> None:
    """Reject forbidden auto-close keywords for overlays that opt in.

    No-op when the ticket's overlay (the active one when the ticket records
    none) does not set ``config.forbid_close_keywords``. Raises
    ``SystemExit(1)`` (the CLI gate convention) with the offending line(s) +
    suggested rewrite when a keyword is found in the MR description or any
    branch commit body.
    """
    if not get_overlay(ticket.overlay or None).config.forbid_close_keywords:
        return

    sources = _scan_sources(worktree)

    offenders: list[str] = []
    for source in sources:
        offenders.extend(_offending_lines(source))
    if not offenders:
        return

    bullets = "\n".join(f"  - {line}\n    → suggest: {_suggest_rewrite(line)}" for line in offenders)
    msg = (
        "Refusing to ship: this overlay manages issue closure via forge "
        "linked-items, not auto-close trailers. The MR description or a "
        "commit body contains a forbidden auto-close keyword:\n"
        f"{bullets}\n"
        "Rewrite the trailer to `Relates to` (or `Refs`/`See`) and retry "
        "`pr create`."
    )
    raise SystemExit(msg)
