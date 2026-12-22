"""The factory's self-review of its own MR, posted as one note right after the MR opens.

Only a passing review is posted: one line naming the verdict and the head it judged, behind a hidden
marker, so each head carries one note. A re-run posts nothing, and a new head gets its own note. A hold
is the factory's own state and posts nothing: its findings stay on the ticket and go to the owner, never
onto the MR. A hold also retires every hold note still standing and the note of the head it judged, and a
passing review takes those notes over, so no note outlives the review it reports. The post goes through
the forge writer that opened the MR and the outbound send gate; the review-evidence row it records is
what the colleague review request is gated on. ``Ticket.release_opened_mr`` queues it for the
worker once the e2e gate lets the opened MR's review go out (at the MR open, or when its published
E2E run is recorded) and that transaction commits, so it outlives the shipping run. A post that
fails never fails the ship: it is logged and queued as a retry task.
"""

import logging
import re
from collections.abc import Collection, Mapping, Sequence
from contextvars import copy_context
from dataclasses import dataclass
from datetime import timedelta
from enum import StrEnum
from functools import partial

from django.core.exceptions import ImproperlyConfigured
from django.db import transaction
from django.tasks import task
from django.utils import timezone

from teatree.core.admission.dispatch_mask import job_outstanding
from teatree.core.backend_factory import code_host_from_overlay
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.forge_host_factory import code_host_for_writing
from teatree.core.modelkit.forge_readability import head_sha_unreadable
from teatree.core.models import PullRequest, ReviewEvidence, Ticket
from teatree.core.models.auto_review_dispatch import AutoReviewDispatch
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.models.self_review import HeldFinding, SelfReview
from teatree.core.models.self_review_nits import code_nit_keys
from teatree.core.models.ticket_review_state import has_passed_review
from teatree.core.publishing.egress_observer import forge_write_or_preview
from teatree.core.review.code_review_wording import (
    CODE_REVIEW,
    LEGACY_NOTE_LABEL,
    NOTE_LABEL,
    NOTE_MARKER,
    note_headline,
)
from teatree.core.self_forge_identities import issue_author_login, ours_or_unnamed
from teatree.core.send_proxy import route_forge_write
from teatree.types import RawAPIDict
from teatree.utils.url_slug import pr_ref_from_url
from teatree.visibility import marker, marker_pattern

logger = logging.getLogger(__name__)

NOTE_LOOK_DELAYS = tuple(timedelta(minutes=minutes) for minutes in (5, 15, 30, 60, 120))

MARKER_PREFIX = f"<!-- {marker(NOTE_MARKER)}:"
#: The one reader of a posted note; a note from before the marker named the verdict carries the head only.
_NOTE_RE = re.compile(rf"\s*<!-- {marker_pattern(NOTE_MARKER)}: sha=(?P<head>[0-9a-f]+) (?:verdict=(?P<verdict>\S+) )?")
_RETIRED = "superseded"
_PASSED = ReviewVerdict.Verdict.MERGE_SAFE
ACTION = "self_review_note"


def is_hold_note(body: str) -> bool:
    """Whether *body* is the factory's own code-review note saying its review held a head."""
    return (noted := _NOTE_RE.match(body)) is not None and noted["verdict"] == ReviewVerdict.Verdict.HOLD


class SelfReviewNoteError(RuntimeError):
    """The note could not be posted or proved present; the caller queues a retry."""


class NoteWrite(StrEnum):
    POSTED = "posted"
    UPDATED = "updated"
    PRESENT = "already present"
    RETIRED = "retired"
    KEPT_OFF = "kept off the merge request"


@dataclass(frozen=True, slots=True)
class NoteTarget:
    """The merge request one note is written on."""

    host: CodeHostBackend
    slug: str
    pr_id: int
    pr_url: str

    @property
    def forge(self) -> str:
        ref = pr_ref_from_url(self.pr_url)
        return ref.host_kind if ref is not None else ""

    def notes(self, *, otherwise: str) -> list[RawAPIDict]:
        """The merge request's notes but those someone else wrote; an unread list raises, saying what *otherwise* is.

        While our own login cannot be read every note counts, so none of ours is ever posted twice.
        """
        try:
            listed = self.host.list_pr_comments(repo=self.slug, pr_iid=self.pr_id)
        except Exception as exc:
            msg = f"could not read the notes of {self.pr_url}, so {otherwise}"
            raise SelfReviewNoteError(msg) from exc
        return ours_or_unnamed(listed, self.pr_url, host=self.host)


def _write_note(where: NoteTarget, note_id: int | None, body: str) -> None:
    """Post *body*, or edit the note *note_id* into it."""
    verb = "post" if note_id is None else "edit"
    try:
        if note_id is None:
            answer = where.host.post_pr_comment(repo=where.slug, pr_iid=where.pr_id, body=body)
        else:
            answer = where.host.update_pr_comment(repo=where.slug, pr_iid=where.pr_id, comment_id=note_id, body=body)
    except Exception as exc:
        msg = f"the forge refused the {CODE_REVIEW} note {verb} on {where.pr_url}"
        raise SelfReviewNoteError(msg) from exc
    if answer.get("error"):
        msg = f"the forge refused the {CODE_REVIEW} note {verb} on {where.pr_url}: {answer['error']}"
        raise SelfReviewNoteError(msg)


@dataclass(frozen=True, slots=True)
class SelfReviewNote:
    """The one line a passing review of *head* leaves on its merge request; a hold has no note."""

    head: str

    @property
    def marker(self) -> str:
        return f"{MARKER_PREFIX} sha={self.head} verdict={_PASSED} -->"

    @property
    def _headline(self) -> str:
        return note_headline(_PASSED, self.head)

    def carried_by(self, body: str) -> bool:
        """Whether *body* already carries this exact review: same head and verdict.

        A note posted before the marker named the verdict carries the head only; it counts for the verdict
        its headline names, so a later verdict at the same head still edits it.
        """
        legacy = f"{MARKER_PREFIX} sha={self.head} -->" in body
        headlines = (self._headline, note_headline(_PASSED, self.head, label=LEGACY_NOTE_LABEL))
        return self.marker in body or (legacy and any(headline in body for headline in headlines))

    @classmethod
    def merge_refusal(cls, notes: Sequence[Mapping[str, object]], head: str, *, writers: Collection[str]) -> str:
        """Why the factory may not merge its own merge request at *head*, or ``""`` once a published note passes it.

        Only a published note (one with an id) one of *writers* wrote counts. A replaced note neither passes nor
        holds the head; any other verdict than a pass holds it.
        """
        passing, ours = cls(head.strip().lower()), {writer.casefold() for writer in writers}
        said: list[str] = []
        for note in notes:
            body = str(note.get("body") or "")
            if (noted := _NOTE_RE.match(body)) is None or noted["head"] != passing.head:
                continue
            if isinstance(note.get("id"), int) and issue_author_login(note).casefold() in ours:
                said.append(_PASSED.value if passing.carried_by(body) else noted["verdict"] or "")
        said = [verdict for verdict in dict.fromkeys(said) if verdict]
        if not said:
            return f"no published {CODE_REVIEW} note names the head {passing.head[:12]}"
        if _PASSED in said and set(said) <= {_PASSED, _RETIRED}:
            return ""
        return f"the {CODE_REVIEW} note at {passing.head[:12]} says {', '.join(said)}, not {_PASSED}"

    def _is_head_note(self, body: str) -> bool:
        return body.lstrip().startswith(f"{MARKER_PREFIX} sha={self.head} ")

    def render(self) -> str:
        return f"{self.marker}\n{self._headline}"

    def post_once(
        self, host: CodeHostBackend, *, slug: str, pr_id: int, pr_url: str, only_over_a_note: bool = False
    ) -> NoteWrite:
        """Post this head's note, or edit it in place when the head already has one; what this call did.

        A passing review also takes over every hold note of an earlier head, so none stays standing; with
        *only_over_a_note* it is written there or nowhere.
        """
        where = NoteTarget(host, slug, pr_id, pr_url)
        comments = where.notes(otherwise=f"the {CODE_REVIEW} note is not posted twice")
        heads = [comment for comment in comments if self._is_head_note(str(comment.get("body") or ""))]
        carried = any(self.carried_by(str(comment.get("body") or "")) for comment in heads)
        targets = [] if carried or not heads else [self._first_note_id(heads, pr_url)]
        targets += [note for note in self._standing_holds(comments) if note not in targets]
        if not targets and (carried or only_over_a_note):
            return NoteWrite.PRESENT
        body = route_forge_write(forge=where.forge, repo=slug, text=self.render(), action=ACTION, target=pr_url)
        written = NoteWrite.UPDATED if targets else NoteWrite.POSTED
        for note_id in targets or [None]:
            _write_note(where, note_id, body)
        return written

    def _first_note_id(self, heads: Sequence[Mapping[str, object]], pr_url: str) -> int:
        """The head's first note, by the lowest id, whatever order the forge lists notes in."""
        ids = [note.get("id") for note in heads]
        if not all(isinstance(note_id, int) for note_id in ids):
            msg = f"{pr_url} lists the {CODE_REVIEW} note of {self.head[:12]} without an id, so it is not posted twice"
            raise SelfReviewNoteError(msg)
        return min(note_id for note_id in ids if isinstance(note_id, int))

    @staticmethod
    def _standing_holds(comments: Sequence[Mapping[str, object]]) -> list[int]:
        return [
            note_id
            for note in comments
            if is_hold_note(str(note.get("body") or "")) and isinstance(note_id := note.get("id"), int)
        ]


def write_review_note(where: NoteTarget, *, head: str, verdict: str, only_over_a_note: bool = False) -> NoteWrite:
    """Post a passing review of *head* once; a hold retires the notes it contradicts; an unverified one writes none."""
    if verdict == _PASSED:
        return SelfReviewNote(head).post_once(
            where.host, slug=where.slug, pr_id=where.pr_id, pr_url=where.pr_url, only_over_a_note=only_over_a_note
        )
    if verdict == ReviewVerdict.Verdict.HOLD:
        return _retire_notes(where, head)
    return NoteWrite.KEPT_OFF


def _retire_notes(where: NoteTarget, held_head: str) -> NoteWrite:
    """Edit every standing hold note, and the note of *held_head*, to say a later review replaced it."""
    retired = False
    for comment in where.notes(otherwise=f"no earlier {CODE_REVIEW} note is retired"):
        body = str(comment.get("body") or "")
        noted = _NOTE_RE.match(body)
        note_id = comment.get("id")
        if noted is None or not isinstance(note_id, int) or noted["verdict"] == _RETIRED:
            continue
        if not (is_hold_note(body) or noted["head"] == held_head):
            continue
        text = (
            f"{MARKER_PREFIX} sha={noted['head']} verdict={_RETIRED} -->\n"
            f"**{NOTE_LABEL}** at `{noted['head'][:12]}`: replaced by a later review."
        )
        routed = route_forge_write(forge=where.forge, repo=where.slug, text=text, action=ACTION, target=where.pr_url)
        _write_note(where, note_id, routed)
        retired = True
    return NoteWrite.RETIRED if retired else NoteWrite.KEPT_OFF


def publish_self_review_note(
    ticket: Ticket | None, pr_url: str, *, host: CodeHostBackend | None = None, attempt: int = 0, pushed_head: str = ""
) -> str:
    """Post the self-review of *pr_url*'s live head once, and record the review evidence; says what it did.

    A live head no self-review judged gets its review queued and a later look, and so does a
    *pushed_head* the forge does not show yet: the note is owed until the head that was pushed carries it.
    """
    ref = pr_ref_from_url(pr_url)
    if ref is None:
        msg = f"{pr_url!r} is not a pull request URL"
        raise SelfReviewNoteError(msg)
    forge = host if host is not None else _code_host(ticket, pr_url)
    try:
        head = forge.fetch_live_head_sha(slug=ref.slug, pr_id=ref.pr_id).strip().lower()
    except Exception as exc:
        msg = f"could not read the head of {pr_url}"
        raise SelfReviewNoteError(msg) from exc
    if head_sha_unreadable(head):
        msg = f"the forge named no head for {pr_url}"
        raise SelfReviewNoteError(msg)
    look = _LaterLook(None if ticket is None else int(ticket.pk), pr_url, attempt, pushed_head.strip().lower())
    not_live_yet = look.pushed_head not in {"", head}
    review, reviewer = _review_at(ticket, ref.slug, ref.pr_id, head)
    if review is None:
        # A head about to be replaced by the push in flight gets no review of its own, only the later look.
        follow_up = look.queue() if not_live_yet else _follow_up_unreviewed(ticket, head, look)
        return f"no {CODE_REVIEW} of {head[:12]}, nothing posted on {pr_url}: {follow_up}"
    held = ReviewVerdict.Verdict.HOLD if review.requires_new_head else review.verdict
    written = write_review_note(
        NoteTarget(forge, ref.slug, ref.pr_id, pr_url), head=head, verdict=_PASSED if review.passed else held
    )
    if review.passed and ticket is not None:
        _record_evidence(ticket, review, head=head, slug=ref.slug, reviewer=reviewer)
    outcome = f"{CODE_REVIEW} note {written} on {pr_url} at {head[:12]}"
    if not not_live_yet:
        return outcome
    return f"{outcome}; the pushed head {look.pushed_head[:12]} is not the live one yet: {look.queue()}"


def _review_at(ticket: Ticket | None, slug: str, pr_id: int, head: str) -> tuple[SelfReview | None, str]:
    """The review that judged *head* and its reviewer: the ticket's own, else a verdict an armed review left.

    Once the ticket shipped, a passing verdict on the merge request governs over the ticket's own hold of that head.
    A verdict's nits are settled: its merge request is open, so none of them asks for a new head.
    """
    own = None if ticket is None else SelfReview.newest_at(ticket, head, repo=slug)
    governs = ticket is not None and own is not None and (own.passed or ticket.state in Ticket.pre_ship_states())
    verdict = None if governs else ReviewVerdict.objects.speaking_verdict_at(slug=slug, pr_id=pr_id, head_sha=head)
    if own is not None and (verdict is None or not verdict.is_merge_safe()):
        return own, f"self-reviewer-task-{own.task_pk}"
    if verdict is None:
        return None, ""
    rows = verdict.findings if isinstance(verdict.findings, list) else []
    held = tuple(HeldFinding.from_dict(row) for row in rows if isinstance(row, dict))
    judged = SelfReview(0, verdict.verdict, reviewed_sha=head, findings=held, nits_settled=code_nit_keys(held))
    return judged, verdict.reviewer_identity


def publish_after_open(ticket_id: int, *, pushed_heads: Mapping[str, str] | None = None) -> None:
    """Post the self-review note on each open MR of the ticket; a failure is logged and queued, never raised.

    *pushed_heads* names, per MR URL, the head the caller is pushing when the forge may still show an older one.
    """
    ticket = Ticket.objects.filter(pk=ticket_id).first()
    if ticket is None:
        return
    for pr_url in PullRequest.objects.live().filter(ticket=ticket).values_list("url", flat=True):
        try:
            logger.info(
                "%s", publish_self_review_note(ticket, pr_url, pushed_head=(pushed_heads or {}).get(pr_url, ""))
            )
        except Exception:
            logger.exception("Self-review note on %s not posted; queueing a retry", pr_url)
            _queue_retry(ticket_id, pr_url)


def look_after_push(ticket_id: int, pr_url: str, pushed_head: str) -> str:
    """Queue the first delayed look at *pr_url* for a head pushed onto its open MR."""
    return _LaterLook(ticket_id, pr_url, 0, pushed_head.strip().lower()).queue()


@task()
def publish_self_review_notes(ticket_id: int) -> None:
    publish_after_open(ticket_id)


#: The forge write a preview reports when the self-review notes are posted in this process.
SELF_REVIEW_NOTES_WRITE = "self_review_notes_write"


def publish_once_committed(ticket_id: int) -> None:
    """Hand the ticket's notes to the worker once this transaction commits, never to the committing process.

    The callback runs in the context it was queued in, so a preview reports its post under that authorship.
    """
    transaction.on_commit(partial(copy_context().run, _enqueue_publish, ticket_id), robust=True)


def _enqueue_publish(ticket_id: int) -> None:
    if job_outstanding(publish_self_review_notes.module_path, ticket_id):
        return
    try:
        publish_self_review_notes.enqueue(ticket_id)
    except Exception:
        logger.exception("Could not queue the self-review notes of ticket %s; posting them in this process", ticket_id)
        forge_write_or_preview(f"ticket {ticket_id}", SELF_REVIEW_NOTES_WRITE, partial(publish_after_open, ticket_id))


def queue_unrecorded_note(ticket: Ticket, head: str, *, repo: str) -> None:
    """Queue the note a merge_safe self-review of *head* still owes because no evidence of it was recorded."""
    head = head.strip().lower()
    if not head or not has_passed_review(ticket):
        return
    evidence = ReviewEvidence.objects.cold_review_at(ticket, repo=repo, head=head)
    if evidence is not None and evidence.passes():
        return
    review = SelfReview.newest_at(ticket, head, repo=repo)
    if review is not None and review.passed:
        publish_once_committed(int(ticket.pk))


@task()
def retry_self_review_note(ticket_id: int, pr_url: str, attempt: int = 0, pushed_head: str = "") -> str:
    """The queued retry: a failure here stays on its task row for the next look."""
    return publish_self_review_note(Ticket.objects.get(pk=ticket_id), pr_url, attempt=attempt, pushed_head=pushed_head)


@dataclass(frozen=True, slots=True)
class _LaterLook:
    """The next delayed look at one MR's note, bounded by ``NOTE_LOOK_DELAYS``."""

    ticket_id: int | None
    pr_url: str
    attempt: int
    pushed_head: str

    def queue(self) -> str:
        if self.ticket_id is None:
            return "no ticket owns it, so no later look is queued"
        if self.attempt >= len(NOTE_LOOK_DELAYS):
            logger.error(
                "Self-review note on %s is still owed after %d looks; no further look is queued",
                self.pr_url,
                self.attempt,
            )
            return "no further look is queued"
        if not retry_self_review_note.get_backend().supports_defer:
            logger.error("Self-review note on %s is owed and the task backend cannot defer a look", self.pr_url)
            return "the task backend cannot defer a look"
        try:
            retry_self_review_note.using(run_after=timezone.now() + NOTE_LOOK_DELAYS[self.attempt]).enqueue(
                self.ticket_id, self.pr_url, self.attempt + 1, self.pushed_head
            )
        except Exception:
            logger.exception("Could not queue the next look at the self-review note on %s", self.pr_url)
            return "the next look could not be queued"
        return f"look {self.attempt + 1} of {len(NOTE_LOOK_DELAYS)} is queued"


def _follow_up_unreviewed(ticket: Ticket | None, head: str, look: _LaterLook) -> str:
    """Queue the (bounded) review of a live *head* no self-review judged, and the look that posts its note.

    A review already armed on the MR for *head* is waited for: the next look posts the note its verdict carries.
    """
    if (ref := pr_ref_from_url(look.pr_url)) is not None and AutoReviewDispatch.objects.filter(
        slug=ref.slug, pr_id=ref.pr_id, head_sha=head
    ).exclude(state=AutoReviewDispatch.State.RESOLVED).exists():
        return look.queue()
    if ticket is None:
        return f"no ticket owes a {CODE_REVIEW} of it"
    owed = SelfReview.owed_before_open(ticket, head, repo=ref.slug if ref else "")
    if not owed:
        return f"this ticket owes no {CODE_REVIEW}"
    later = look.queue()
    logger.warning("No self-review of %s on %s, nothing posted: %s (%s)", head[:12], look.pr_url, owed, later)
    return later


def _queue_retry(ticket_id: int, pr_url: str) -> None:
    try:
        retry_self_review_note.enqueue(ticket_id, pr_url)
    except Exception:
        logger.exception("Could not queue the self-review note retry for %s", pr_url)


def _record_evidence(ticket: Ticket, review: SelfReview, *, head: str, slug: str, reviewer: str) -> None:
    with transaction.atomic():
        Ticket.objects.select_for_update().only("pk").get(pk=ticket.pk)
        current = ReviewEvidence.objects.cold_review_at(ticket, repo=slug, head=head)
        if current is None or not current.passes():
            ReviewEvidence.record(
                ticket=ticket,
                kind=ReviewEvidence.Kind.COLD_REVIEW,
                reviewer_identity=reviewer,
                verdict=review.verdict,
                head_sha=head,
                repos=[slug],
            )


def _code_host(ticket: Ticket | None, pr_url: str) -> CodeHostBackend:
    """The host that writes on *pr_url* for its ticket's or its repository's overlay, else the active overlay's."""
    try:
        host = code_host_for_writing(pr_url, "" if ticket is None else ticket.overlay)
    except ImproperlyConfigured:
        host = None
    host = host or code_host_from_overlay()
    if host is None:
        msg = f"no code host serves {pr_url}"
        raise SelfReviewNoteError(msg)
    return host
