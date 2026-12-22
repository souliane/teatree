"""What the factory DOES about a review finding — fix it, or post about it.

The rule, keyed on the merge request's AUTHOR and nothing else:

* the author is **one of ours** (the operator, or a bot the operator declared as
    themselves) — **FIX IT**. The finding is implemented on the MR's own branch and
    pushed. A comment there merely registers a defect against ourselves;
* **any other author** — **POST**. The finding is surfaced as a review comment and
    the colleague's branch is never touched.

The discriminator is the author because neither the repo nor the branch answers
the question: a colleague can open an MR on our own repo, and we open MRs on
theirs. The identity set is configuration (``user_identity_aliases`` and the bots
declared for the forge host), never a literal in this file — the bot handle has changed
before. It resolves through
:meth:`~teatree.core.self_forge_identities.MergeRequestAuthor.who_wrote`, the one answer to
whether a merge request is ours.

It fails SAFE: an author that cannot be resolved — blank payload, an identity set
we could not read — is NOT ours, so the disposition is POST. A branch is never
written to on an unresolved identity.

A finding reaches this module as one of two signals:

* a ``review_verdict`` of ``hold`` is a
    :class:`~teatree.core.models.review_verdict.ReviewVerdict` row, read at the PR's
    live head through :class:`ReviewVerdictReader`;
* an inline note on the forge bumps ``user_notes_count``, which
    :class:`~teatree.loop.scanners.my_prs.MyPrsScanner` carries as the
    ``my_pr.draft_notes`` signal.

With the FIX disposition the signal routes to the EXISTING fix lane (``t3:debug``
-> ``persistence._handle_debug`` -> a ``debugging`` task, deduped per head by
:class:`~teatree.core.models.RedMrFixAttempt`) that CI-redness and merge conflicts
already use.

The verdict read is a port, not a direct query, for the same reason
``MyPrsScanner.ci_enricher`` is: the scanner stays free of the ORM, and a caller
that wires no reader degrades to the forge note count rather than losing the lane.
"""

import logging
from dataclasses import dataclass
from enum import Enum
from operator import itemgetter
from typing import Protocol

from teatree.core.models.review_verdict import HeadVerdictState, ReviewVerdict
from teatree.core.review.forge_actors import ForgeActors
from teatree.core.review.verdict_findings import MARKER_PREFIX
from teatree.core.self_forge_identities import MergeRequestAuthor
from teatree.types import RawAPIDict
from teatree.utils.url_slug import pr_ref_from_url

logger = logging.getLogger(__name__)


class FindingDisposition(Enum):
    """What the factory does with a finding on a merge request it reviewed."""

    #: Our own (or our bot's) MR — implement the finding on its branch and push.
    FIX = "fix"
    #: Anyone else's MR — surface it as a review comment; never touch the branch.
    POST = "post"


def disposition_for_author(url: str, author: str, *, overlay: str = "", login: str = "") -> FindingDisposition:
    """FIX only when the merge request at *url* is provably ours: a FIX writes to its branch."""
    wrote = MergeRequestAuthor.who_wrote(url, author, overlay=overlay, login=login)
    return FindingDisposition.FIX if wrote.ours else FindingDisposition.POST


class ReviewVerdictReader(Protocol):
    """Resolves the recorded verdict state, including standing holds, at a PR's live head."""

    def state_for(self, *, url: str, head_sha: str) -> HeadVerdictState | None: ...


@dataclass(slots=True)
class RecordedVerdictReader:
    """Production :class:`ReviewVerdictReader` over the recorded ``ReviewVerdict`` rows.

    Shares ``ReviewVerdict.objects.effective_state_at`` with the merge gate and the
    solo-sweep predicate, so the fix lane and the merge gate can never disagree
    about whether a head is held. An unparsable URL, a blank head, or a DB error
    resolves to ``None`` — "no verdict knowledge", which hands the decision back to
    the forge note count rather than aborting the tick.
    """

    def state_for(self, *, url: str, head_sha: str) -> HeadVerdictState | None:  # noqa: PLR6301 — instance method satisfies the injected ReviewVerdictReader Protocol (mirrors the sibling scanner ports).
        ref = pr_ref_from_url(url)
        if ref is None or not head_sha:
            return None
        try:
            return ReviewVerdict.objects.effective_state_at(slug=ref.slug, pr_id=ref.pr_id, head_sha=head_sha)
        except Exception:
            logger.exception("pr_findings could not read the recorded verdict state for %s", url)
            return None


def unaddressed_review_findings(*, verdict_state: HeadVerdictState | None, notes_count: int) -> bool:
    """Whether this head still owes work for review findings.

    One rule per state, because each state means something different:

    * ``HOLD`` — a cold reviewer looked at THIS head and blocked it. That is a
        finding whether or not anything was posted on the forge: the headless
        reviewer is Bash-denied and RETURNS its findings, so a HOLD frequently
        carries no note at all and the note count alone misses it;
    * ``MERGE_SAFE`` — a cold reviewer looked at THIS head and vouched for it, so
        the notes on it are discharged or were never findings. Acting here would
        burn a dispatch on a PR that is ready to merge;
    * ``NO_MERGE_SAFE`` / ``None`` — nobody has judged this head. The forge's own
        note count is the only evidence there is, so it decides.
    """
    if verdict_state is HeadVerdictState.HOLD:
        return True
    if verdict_state is HeadVerdictState.MERGE_SAFE:
        return False
    return notes_count > 0


def is_open_review_thread(notes: list[RawAPIDict]) -> bool:
    """A thread asks for a change only while it is resolvable and unresolved; a plain comment asks for nothing."""
    return any(note.get("resolvable") is True for note in notes) and not any(
        note.get("resolved") is True for note in notes
    )


_FACTORY_NOTE_MARKERS = (MARKER_PREFIX, "[gate:")


def is_finding_note(note: RawAPIDict, actors: ForgeActors) -> bool:
    """A note any account but the factory's own wrote, a colleague's bot included: it asks for a fix."""
    author = note.get("author")
    login = author.get("username") if isinstance(author, dict) else ""
    body = note.get("body")
    return (
        isinstance(login, str)
        and bool(login.strip())
        and login.strip().casefold() not in actors.system_logins
        and note.get("system") is not True
        and not (isinstance(body, str) and any(marker in body for marker in _FACTORY_NOTE_MARKERS))
    )


def finding_thread_activity(discussions: list[RawAPIDict], actors: ForgeActors) -> tuple[int, int] | None:
    count = 0
    latest_finding_note_id = 0
    for discussion in discussions:
        if not isinstance(discussion, dict) or not isinstance(notes := discussion.get("notes"), list):
            return None
        if not notes or any(not isinstance(note, dict) or not isinstance(note.get("id"), int) for note in notes):
            return None
        if not is_open_review_thread(notes):
            continue
        latest = max(notes, key=itemgetter("id"))
        if not is_finding_note(latest, actors):
            continue
        count += 1
        latest_finding_note_id = max(latest_finding_note_id, latest["id"])
    return count, latest_finding_note_id


__all__ = [
    "FindingDisposition",
    "RecordedVerdictReader",
    "ReviewVerdictReader",
    "disposition_for_author",
    "finding_thread_activity",
    "is_finding_note",
    "is_open_review_thread",
    "unaddressed_review_findings",
]
