"""A branch that changes the CI definition: asked about before its pipeline can run, held, released once approved.

A push is never blocked for it. The branch is pushed without a pipeline (or, where its merge request is already open,
once an admin approves), the merge request waits behind one card, and the approval covers exactly the content it saw.
"""

import hashlib
import logging
from typing import Final, TypedDict, cast

from teatree.agent_sandbox.push_gates import ci_findings
from teatree.core.asking.ladder import ask
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import MAX_EXHIBIT_CHARS, CardOption, QuestionCard
from teatree.core.models import Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.owner_card_subject import ticket_subject
from teatree.core.models.ticket_status import PR_OPEN_HOLD_KEY
from teatree.forge_writer.rules.push import CiFindings
from teatree.started_tickets.push_asks import answered
from teatree.utils import git_run
from teatree.utils.git_forge import ForgeGit
from teatree.utils.run import CommandFailedError

CI_PREFIX: Final = "ci-definition:"
CHANGES_KEY: Final = "ci_definition_changes"
APPROVE: Final = "Approve and open the merge request"
DIFFERENT_APPROACH: Final = "Ask for a different approach"
UNVERIFIED: Final = "unverified"
REASON: Final = "an admin's answer about the CI definition change"
logger = logging.getLogger(__name__)


class HeldBranch(TypedDict):
    digest: str
    files: list[str]


def findings_of(path: str, sha: str, *, forge: ForgeGit | None = None) -> CiFindings:
    """What the commits at *sha* mean for the CI definition; a read that could not be made is made once more."""
    try:
        found = ci_findings(path, remote="origin", local_sha=sha, forge=forge)
        once_more = found.unverified and not found.digest
        return ci_findings(path, remote="origin", local_sha=sha, forge=forge) if once_more else found
    except Exception as exc:
        logger.exception("The CI definition of %s at %s could not be read", path, sha[:12])
        return CiFindings(unverified=f"the check raised {type(exc).__name__}")


def needs_an_answer(findings: CiFindings) -> bool:
    return bool(findings.changed or findings.unverified)


def digest_of(findings: CiFindings, sha: str) -> str:
    """The content the admins approve: the CI files' content, or for files nobody could read, that one head."""
    return findings.digest or hashlib.sha256(f"{UNVERIFIED} {sha}".encode()).hexdigest()


def _files(findings: CiFindings) -> list[str]:
    return sorted(findings.changed) or [UNVERIFIED]


def marker_of(ticket: Ticket, branch: str, digest: str) -> str:
    return f"{CI_PREFIX}{ticket.pk}:{hashlib.sha256(branch.encode()).hexdigest()[:8]}:{digest[:12]}"


def _cards(ticket: Ticket, branch: str, digest: str) -> list[DeferredQuestion]:
    return list(
        DeferredQuestion.objects.filter(dedupe_marker__startswith=marker_of(ticket, branch, digest)).order_by("pk")
    )


def approved(ticket: Ticket, branch: str, findings: CiFindings, sha: str) -> bool:
    """An admin approved the CI files *branch* holds at *sha*; a later push that leaves them as they are stays so."""
    return any(answered(card, APPROVE) for card in _cards(ticket, branch, digest_of(findings, sha)))


def held(ticket: Ticket) -> dict[str, HeldBranch]:
    """Per held branch, the content digest and files the open card asks about."""
    return cast("dict[str, HeldBranch]", dict(((ticket.extra or {}).get(PR_OPEN_HOLD_KEY) or {}).get("branches") or {}))


def _log(path: str, sha: str, files: list[str], *flags: str) -> str:
    return git_run.run_strict(
        repo=path, args=["log", *flags, "--format=%h %s", sha, "--not", "--remotes=origin", "--", *files]
    )


def _diff_summary(path: str, sha: str, files: list[str], findings: CiFindings) -> str:
    """The patch the admins decide on; a patch too long for a card gives its stat."""
    if files == [UNVERIFIED]:
        return "\n".join(findings.lines())
    try:
        patch = _log(path, sha, files, "--patch", "--stat")
        return patch if len(patch) <= MAX_EXHIBIT_CHARS else _log(path, sha, files, "--stat")
    except CommandFailedError:
        logger.warning("The CI definition diff in %s could not be read; the card carries no diff", path)
        return ""


def _ask(ticket: Ticket, branch: str, digest: str, files: list[str], *, summary: str) -> None:
    cards = _cards(ticket, branch, digest)
    if any(card.is_pending or card.answered_at is not None for card in cards):
        return
    question = "This branch changes the CI definition: approve it and open the merge request, or ask for another way?"
    card = QuestionCard(
        decision=AdminDecision.ARCHITECTURE,
        checked=("No pipeline of this branch runs and its merge request is not open until an answer.",),
        blocker="Only an admin says whether the factory may change what the pipelines run.",
        why="A CI definition decides which jobs the pipelines run and with what.",
        options=(
            CardOption(APPROVE, "The merge request opens and its pipeline runs.", recommended=True),
            CardOption(DIFFERENT_APPROACH, "The ticket is worked again without the CI definition change."),
        ),
        about=ticket_subject(ticket),
        exhibit=summary,
    ).with_quote(question, f"The branch changes {', '.join(files)}.")
    marker = marker_of(ticket, branch, digest)
    ask(question, card=card, marker=f"{marker}:{len(cards)}" if cards else marker)


def _supersede(ticket: Ticket, branch: str, digest: str, reason: str) -> None:
    for card in DeferredQuestion.pending().filter(dedupe_marker__startswith=marker_of(ticket, branch, digest)):
        card.mark_stale(reason, resolver_id="factory")


def record(ticket: Ticket, *, path: str, branch: str, sha: str, findings: CiFindings) -> None:
    """Hold the merge request on this branch's content and ask once; a card about older content is withdrawn."""
    files, digest = _files(findings), digest_of(findings, sha)
    before = held(ticket).get(branch)
    ticket.merge_extra(
        merge_into_dicts={
            CHANGES_KEY: {branch: files},
            PR_OPEN_HOLD_KEY: {
                "reason": REASON,
                "by": CI_PREFIX,
                "branches": {**held(ticket), branch: {"digest": digest, "files": files}},
            },
        }
    )
    if before is not None and before["digest"] != digest:
        _supersede(ticket, branch, before["digest"], "a later push changed the CI definition differently")
    _ask(ticket, branch, digest, files, summary=_diff_summary(path, sha, files, findings))


def chase(ticket: Ticket) -> None:
    """A hold with no open card, because it was dismissed or never raised, gets its card again."""
    for branch, entry in held(ticket).items():
        _ask(ticket, branch, entry["digest"], entry["files"], summary="")


def release(ticket: Ticket, branch: str, *, stale_cards: bool) -> None:
    """Only this branch's hold goes; the hold ends with its last branch."""
    entry = held(ticket).get(branch)
    if entry is None:
        return
    rest = {name: kept for name, kept in held(ticket).items() if name != branch}
    changes = [(CHANGES_KEY, branch)]
    if rest:
        ticket.merge_extra(merge_into_dicts={PR_OPEN_HOLD_KEY: {"branches": rest}}, pop_keys=changes)
    else:
        ticket.merge_extra(pop_keys=[PR_OPEN_HOLD_KEY, *changes])
    if stale_cards:
        _supersede(ticket, branch, entry["digest"], "the branch no longer changes the CI definition")


def changed_files(ticket: Ticket) -> list[str]:
    recorded = (ticket.extra or {}).get(CHANGES_KEY) or {}
    return sorted({name for files in recorded.values() for name in files if name != UNVERIFIED})
