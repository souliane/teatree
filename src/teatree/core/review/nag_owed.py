"""The forge decision each review re-ask uses to determine whose move it is."""

import logging
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from enum import StrEnum
from hashlib import sha256

from django.core.cache import cache as django_cache

from teatree.core.backend_protocols import (
    HEAD_SHA_UNREADABLE,
    CodeHostBackend,
    DraftState,
    PrOpenState,
    approval_granted,
    approval_withdrawn,
)
from teatree.core.intake.forge_payload import author_of
from teatree.core.publishing.forge_head import read_forge_head
from teatree.core.review.forge_actors import ForgeActors, forge_user_type
from teatree.core.review.posted_threads import machine_written
from teatree.core.review.standing_reviews import (
    STANDING_REVIEW_STATES,
    is_approval,
    is_change_request,
    is_draft,
    is_unreadable,
    review_state,
    standing_reviews,
)
from teatree.core.self_forge_identities import MergeRequestAuthor
from teatree.types import RawAPIDict
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)
# A suppressed request is read again at most this often, so a silent row costs no forge reads per tick.
SUPPRESSION_HOLD_SECONDS = 3600
#: GitLab keeps an approval and a "requested changes" review as system notes with these bodies; an approval a
#: later push reset survives only as its note.
APPROVAL_NOTE = "approved this merge request"
REQUESTED_CHANGES_NOTE = "requested changes"


class NagVerdict(StrEnum):
    OWED = "owed"
    MERGED = "merged"
    CLOSED = "closed"
    DRAFT = "draft"
    APPROVED = "approved"
    REVIEWED = "reviewed"
    UNREADABLE = "unreadable"


@dataclass(frozen=True, slots=True)
class NagDecision:
    verdict: NagVerdict
    reason: str = ""

    @property
    def owed(self) -> bool:
        return self.verdict is NagVerdict.OWED


class ForgeReviewActivity(StrEnum):
    NONE = ""
    APPROVED = "approved"
    REVIEWED_BY_SOMEONE_ELSE = "reviewed by someone else"


class ReviewActivityUnreadableError(ValueError):
    pass


def forge_review_activity(
    mr_url: str, host: CodeHostBackend, *, also_ignore: Iterable[str] = ()
) -> ForgeReviewActivity:
    """An approval by a person, or a review by anyone but the author, automation or *also_ignore*; reads raise."""
    activity = _review_activity(mr_url, host)
    actors = ForgeActors.for_url(mr_url)
    approvals = [note for note in standing_reviews(activity).values() if is_approval(note)]
    if any(not actors.is_automation(author_of(n), user_type=forge_user_type(n)) for n in approvals):
        return ForgeReviewActivity.APPROVED
    if forge_reviewers(mr_url, host, also_ignore=also_ignore, activity=activity):
        return ForgeReviewActivity.REVIEWED_BY_SOMEONE_ELSE
    return ForgeReviewActivity.NONE


def forge_reviewers(
    mr_url: str,
    host: CodeHostBackend,
    *,
    also_ignore: Iterable[str] = (),
    activity: list[RawAPIDict] | None = None,
) -> frozenset[str]:
    """The forge logins that reviewed: an approval, a note or "requested changes", never the author or automation.

    A note a tool or an agent wrote (:func:`posted_threads.machine_written`) is automation whatever account posted it.

    The one forge answer to "who engaged with this merge request"; an unreadable read raises.
    """
    notes = _review_activity(mr_url, host) if activity is None else activity
    author = host.get_pr_author(pr_url=mr_url).strip().casefold()
    if not author:
        raise ReviewActivityUnreadableError(mr_url)
    ignored = {name.casefold() for name in also_ignore} | {author}
    actors = ForgeActors.for_url(mr_url)
    reviewers: set[str] = set()
    for note in notes:
        system_note = note.get("system") is True and not _is_review_system_note(note)
        if system_note or machine_written(str(note.get("body") or "")):
            continue
        name = author_of(note)
        if not name:
            raise ReviewActivityUnreadableError(mr_url)
        if name.casefold() not in ignored and not actors.is_automation(name, user_type=forge_user_type(note)):
            reviewers.add(name)
    return frozenset(reviewers)


def _review_activity(mr_url: str, host: CodeHostBackend) -> list[RawAPIDict]:
    ref = pr_ref_from_url(mr_url)
    if ref is None:
        raise ReviewActivityUnreadableError(mr_url)
    activity = host.list_pr_review_activity(repo=ref.slug, pr_iid=ref.pr_id)
    if not isinstance(activity, list) or not all(isinstance(note, dict) for note in activity):
        raise ReviewActivityUnreadableError(mr_url)
    return activity


def _still_stands(note: RawAPIDict, words: dict[str, RawAPIDict]) -> bool:
    """A stated review counts only while it is its reviewer's latest; a GitLab system note always counts."""
    return "state" not in note or words.get(author_of(note).casefold()) is note


def _is_a_review_verdict(note: RawAPIDict) -> bool:
    """A GitHub review that is a verdict or carries no words of its own; its line comments are read on their own."""
    state = review_state(note)
    return bool(state) and (
        state in STANDING_REVIEW_STATES or is_draft(note) or not str(note.get("body") or "").strip()
    )


def _is_review_system_note(note: RawAPIDict) -> bool:
    return is_approval(note) or str(note.get("body") or "").strip() in {APPROVAL_NOTE, REQUESTED_CHANGES_NOTE}


def review_ask_decision(mr_url: str, host: CodeHostBackend) -> NagDecision:
    """An open, non-draft request with zero required votes is still owed until someone approves.

    Both reminder paths hold when the forge cannot establish the approval state.
    """
    settled = _open_state_decision(mr_url, host)
    if settled is not None:
        return settled
    ref = pr_ref_from_url(mr_url)
    if ref is None:
        return NagDecision(NagVerdict.UNREADABLE, "the merge-request URL does not parse")
    draft = _draft_state(host, ref.slug, ref.pr_id)
    if draft is not DraftState.NOT_DRAFT:
        return NagDecision(NagVerdict.DRAFT) if draft is DraftState.DRAFT else _unreadable("the draft state")
    try:
        approvals = host.get_mr_approvals(repo=ref.slug, pr_iid=ref.pr_id)
        if approval_granted(approvals):
            return _approval_decision(mr_url, host)
        if approval_withdrawn(approvals):
            return NagDecision(NagVerdict.OWED)
    except Exception:
        logger.warning("nag_owed: approval probe failed for %s", mr_url, exc_info=True)
    return _unreadable("the approval state")


def nag_decision(mr_url: str, host: CodeHostBackend) -> NagDecision:
    """Whether a reminder is owed, by whose move it is; the owner's own notes count as a review here.

    The author's move holds it: changes requested and no commit pushed since, an open review thread, or a
    comment no thread tracks (whose move that is stays unread, so it holds). The reviewer's
    move owes it: a reaction or a reply in Slack, an approval while another is still needed, or every review
    thread resolved. An approver is never named (``forge_current_approvers``).
    """
    decision = review_ask_decision(mr_url, host)
    if not decision.owed:
        return decision
    try:
        activity = _review_activity(mr_url, host)
        author = host.get_pr_author(pr_url=mr_url).strip().casefold()
    except Exception as exc:  # noqa: BLE001 — a forge read must never crash a tick.
        logger.warning("nag_owed: review-activity read failed for %s: %s", mr_url, exc)
        return _unreadable("the reviewer activity")
    if not author:
        return _unreadable("the merge request author")
    if any(is_unreadable(note) for note in standing_reviews(activity).values()):
        return _unreadable("a reviewer's latest review")
    if _authors_move(mr_url, activity, author, head=lambda: _live_head(mr_url, host)):
        return NagDecision(NagVerdict.REVIEWED)
    return decision


def _approval_decision(mr_url: str, host: CodeHostBackend) -> NagDecision:
    activity = _review_activity(mr_url, host)
    if not any(is_approval(note) for note in standing_reviews(activity).values()):
        return _unreadable("who approved the current head")
    current = forge_current_approvers(mr_url, host, activity=activity)
    return NagDecision(NagVerdict.APPROVED if current else NagVerdict.OWED)


def forge_current_approvers(
    mr_url: str, host: CodeHostBackend, *, activity: list[RawAPIDict] | None = None
) -> frozenset[str]:
    """The colleagues whose standing approval covers the latest push."""
    notes = _review_activity(mr_url, host) if activity is None else activity
    standing = {name: note for name, note in standing_reviews(notes).items() if is_approval(note)}
    if not standing:
        return frozenset()
    votes = read_forge_head(mr_url, fresh=True).votes
    if {vote.login for vote in votes if vote.login} != standing.keys() - {""}:
        raise ReviewActivityUnreadableError(mr_url)
    if "" in standing or any(not vote.login for vote in votes):
        raise ReviewActivityUnreadableError(mr_url)
    login = MergeRequestAuthor.our_login(host, mr_url)
    voters = {vote.login: MergeRequestAuthor.who_wrote(mr_url, vote.login, login=login) for vote in votes}
    if MergeRequestAuthor.UNKNOWN in voters.values():
        raise ReviewActivityUnreadableError(mr_url)
    actors = ForgeActors.for_url(mr_url)
    colleagues = [
        vote
        for vote in votes
        if not voters[vote.login].ours
        and not vote.bot
        and not actors.is_automation(vote.login, user_type=forge_user_type(standing[vote.login]))
    ]
    if any(vote.current is None for vote in colleagues):
        raise ReviewActivityUnreadableError(mr_url)
    return frozenset(vote.login for vote in colleagues if vote.current)


def _live_head(mr_url: str, host: CodeHostBackend) -> str:
    """The head the merge request shows; ``""`` when it cannot be read, so no push is assumed."""
    if (ref := pr_ref_from_url(mr_url)) is None:
        return ""
    try:
        head = host.fetch_live_head_sha(slug=ref.slug, pr_id=ref.pr_id)
    except Exception as exc:  # noqa: BLE001 — a forge read must never crash a tick.
        logger.warning("nag_owed: head read failed for %s: %s", mr_url, exc)
        return ""
    return "" if head == HEAD_SHA_UNREADABLE else head


def _answered_by_a_push(requests: list[RawAPIDict], notes: list[RawAPIDict], head: Callable[[], str]) -> bool:
    """A push after the last change request: GitLab notes it; a GitHub review names the commit it judged."""
    pushed = [_noted_at(note) for note in notes if note.get("system") is True and _is_push_note(note)]
    if pushed and max(pushed) > max(_noted_at(note) for note in requests):
        return True
    judged = {str(note.get("commit_id") or "") for note in requests}
    return "" not in judged and bool(live := head()) and live not in judged


def _authors_move(mr_url: str, notes: list[RawAPIDict], author: str, *, head: Callable[[], str]) -> bool:
    actors = ForgeActors.for_url(mr_url)

    def by_reviewer(note: RawAPIDict) -> bool:
        name = author_of(note)
        return (
            bool(name) and name.casefold() != author and not actors.is_automation(name, user_type=forge_user_type(note))
        )

    words = standing_reviews(notes)
    requested = [note for note in notes if by_reviewer(note) and _requests_changes(note) and _still_stands(note, words)]
    if requested and not _answered_by_a_push(requested, notes, head):
        return True
    for note in notes:
        if note.get("system") is True or not by_reviewer(note) or _is_a_review_verdict(note):
            continue
        if note.get("resolvable") is not True or note.get("resolved") is not True:
            return True
    return False


def _requests_changes(note: RawAPIDict) -> bool:
    return str(note.get("body") or "").strip() == REQUESTED_CHANGES_NOTE or is_change_request(note)


def _is_push_note(note: RawAPIDict) -> bool:
    body = str(note.get("body") or "")
    return body.startswith("added ") and "commit" in body


def _noted_at(note: RawAPIDict) -> str:
    return str(note.get("created_at") or note.get("submitted_at") or "")


def hold_suppressed(mr_url: str) -> None:
    django_cache.set(_hold_key(mr_url), 1, timeout=SUPPRESSION_HOLD_SECONDS)


def suppression_held(mr_url: str) -> bool:
    return bool(django_cache.get(_hold_key(mr_url)))


def _hold_key(mr_url: str) -> str:
    return "review-nag-suppressed:" + sha256(mr_url.encode()).hexdigest()


def _open_state_decision(mr_url: str, host: CodeHostBackend) -> NagDecision | None:
    try:
        open_state = host.get_pr_open_state(pr_url=mr_url)
    except Exception as exc:  # noqa: BLE001 — a forge read must never crash a tick.
        logger.warning("nag_owed: open-state lookup failed for %s: %s", mr_url, exc)
        return NagDecision(NagVerdict.UNREADABLE, f"the open-state lookup failed: {exc}")
    settled = {PrOpenState.MERGED: NagVerdict.MERGED, PrOpenState.CLOSED: NagVerdict.CLOSED}.get(open_state)
    if settled is not None:
        return NagDecision(settled)
    if open_state is not PrOpenState.OPEN:
        return NagDecision(NagVerdict.UNREADABLE, f"the open state came back {open_state.value}")
    return None


def _unreadable(what: str) -> NagDecision:
    return NagDecision(NagVerdict.UNREADABLE, f"{what} is unreadable")


def _draft_state(host: CodeHostBackend, slug: str, pr_id: int) -> DraftState:
    try:
        return host.fetch_pr_draft_state(slug=slug, pr_id=pr_id)
    except Exception as exc:  # noqa: BLE001 — a draft probe must never crash a tick.
        logger.warning("nag_owed: draft probe failed for %s#%s: %s", slug, pr_id, exc)
        return DraftState.UNKNOWN
