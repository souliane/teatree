"""Ask the OWNER what state a merge request is in, when nothing can decide it.

This is the bot asking its own operator about the operator's own work. It is
NOT a post made as the user to a colleague, so it must never be routed through
or gated by the on-behalf posture — those
govern the user's colleague-facing voice. Arming the publish gate (the shipped
default) would otherwise swallow every one of these questions at exactly the
moment the operator is most careful about what leaves their machine.

:class:`~teatree.core.models.deferred_question.DeferredQuestion` is already that
separate surface: it reaches the owner through
:func:`teatree.core.notify_question_drains.drain_unmirrored_deferred_questions`
over :func:`teatree.core.notify.notify_user`, a bot→owner path with no
``OnBehalfSlackEgress`` anywhere in it. So this module builds a row; it does not
build a channel.

Two bounds keep the surface from becoming noise. The dedupe marker is
``mr-state:`` plus a digest of the canonical url, built from the SAME canonicaliser
the review-request guard and the sanctioned-post command use, so one merge request
can hold at most one open question no matter how many ticks re-derive the
ambiguity; a head-bound ask appends ``@<head12>``, so an owner answer binds to the
commit it was asked about. Above ``MAX_OPEN_QUESTIONS`` open owner questions the ask
is REFUSED rather than queued, so a backlog of undecidable merge requests cannot
arrive as a flood the owner answers none of; the refused merge request is
re-offered on a later tick once a slot frees.
"""

import hashlib
import json
import logging
from collections.abc import Callable, Generator, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import replace
from typing import TYPE_CHECKING

from django.db import transaction
from django.db.models import Q

from teatree.core.gates.review_request_guard import canonical_mr_url
from teatree.core.modelkit.answer_text import option_label
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models.deferred_question import DeferredQuestion

if TYPE_CHECKING:
    from teatree.core.modelkit.card_subject import CardSubject

logger = logging.getLogger(__name__)

AWAITING_COLD_REVIEW = "awaiting_cold_review"
POST_REVIEW_REQUEST = "Post the review request"
REVIEW_REQUEST_OPTIONS = (POST_REVIEW_REQUEST, "I will ask in person", "It is not ready yet")
_POST_WHY = "It is ready, but sending the request was refused, so I am asking before trying again."
_POST_OPTIONS = (
    CardOption(POST_REVIEW_REQUEST, "I send the request to the reviewers now.", recommended=True),
    CardOption(REVIEW_REQUEST_OPTIONS[1], "I send no request to the reviewers."),
    CardOption(REVIEW_REQUEST_OPTIONS[2], "I hold it until you say it is ready."),
)
MR_STATE_PREFIX = "mr-state:"
_HEAD_SEPARATOR = "@"
_OWNER_QUESTION_OBSERVER: ContextVar[Callable[[str], None] | None] = ContextVar(
    "owner_question_observer",
    default=None,
)


@contextmanager
def observe_owner_question_creation(observer: Callable[[str], None]) -> Generator[None]:
    token = _OWNER_QUESTION_OBSERVER.set(observer)
    try:
        yield
    finally:
        _OWNER_QUESTION_OBSERVER.reset(token)


#: Open state questions the owner is asked to hold at once, so a backlog of undecidable
#: merge requests arrives as a pair rather than a flood nobody answers.
MAX_OPEN_QUESTIONS = 2


def mr_state_marker(mr_url: str, *, head_sha: str = "") -> str:
    """The dedupe scope for *mr_url*, narrowed to *head_sha* for a question about one commit."""
    scope = f"{MR_STATE_PREFIX}{hashlib.sha256(canonical_mr_url(mr_url).encode()).hexdigest()[:32]}"
    return f"{scope}{_HEAD_SEPARATOR}{head_sha[:12]}" if head_sha else scope


def head_tag(head_sha: str) -> str:
    """How a head-bound question names, to the reader, the commit it asks about."""
    return f"[head {head_sha[:12]}]"


def ask_mr_state(
    *,
    mr_url: str,
    reason: str,
    options: Sequence[str] = (),
    head_sha: str = "",
    owner: QuestionCard | None = None,
) -> DeferredQuestion | None:
    """Queue a question about *mr_url*'s state; ``None`` when nothing is asked.

    Only an *owner* card reaches the owner, asked as :func:`owner_question_text`; any other ask is the factory's
    own. Returns the already-open row when one exists for this merge request, so a re-ask is
    idempotent and can never be refused by the cap — a merge request already being
    asked about occupies its slot rather than competing for a new one. An owner ask
    supersedes the factory's own open row instead. A *head_sha* ask differs in two
    ways: a head already answered about is never asked about again, and it replaces
    its own kind of open row (see :func:`_replaces`), inheriting that row's slot.
    """
    marker = mr_state_marker(mr_url, head_sha=head_sha)
    owner_ask = owner is not None
    if owner is not None and owner.about is None:
        owner = replace(owner, about=_subject(mr_url, head=head_sha))
    if head_sha and _answered_at(mr_url, head_sha=head_sha, owner_only=owner_ask) is not None:
        return None
    text = owner_question_text(mr_url) if owner_ask else _question_text(mr_url=mr_url, reason=reason, head_sha=head_sha)
    open_owner_questions = DeferredQuestion.owner_pending().filter(dedupe_marker__startswith=MR_STATE_PREFIX)
    with transaction.atomic():
        already_asked = _open_question(mr_url)
        if already_asked is not None and not _replaces(already_asked, marker=marker, text=text, owner_ask=owner_ask):
            return already_asked
        if _needs_a_slot(already_asked, owner_ask=owner_ask) and open_owner_questions.count() >= MAX_OPEN_QUESTIONS:
            logger.info(
                "mr-state question for %s deferred — %s open already (cap %s)",
                mr_url,
                open_owner_questions.count(),
                MAX_OPEN_QUESTIONS,
            )
            return None
        if already_asked is not None:
            already_asked.mark_stale("superseded by a newer question about the merge request")
        question = DeferredQuestion.record(
            text,
            options_json=_options_json(options),
            dedupe_marker=marker,
            card=owner,
        )
    if not question.is_pending:
        return None
    if (observer := _OWNER_QUESTION_OBSERVER.get()) is not None:
        observer(mr_url)
    return question


def _subject(mr_url: str, title: str = "", *, head: str = "") -> "CardSubject":
    from teatree.core.models.owner_card_subject import merge_request_subject

    return merge_request_subject(mr_url, title, head=head)


def _needs_a_slot(open_row: DeferredQuestion | None, *, owner_ask: bool) -> bool:
    """An ask inherits the slot of the row it replaces, unless it puts the factory's own row to the owner."""
    return open_row is None or (owner_ask and open_row.audience != DeferredQuestion.Audience.ADMIN_QUESTION)


def _replaces(open_row: DeferredQuestion, *, marker: str, text: str, owner_ask: bool) -> bool:
    """Whether the ask supersedes *open_row*.

    An owner ask supersedes any internal row. Otherwise only a head-bound ask over
    another head-bound row, and at the same head only an internal row with a
    wording that head has not seen, so a blocker that alternates is asked about
    once, not every pass, and the owner is asked once per head.
    """
    if owner_ask and open_row.audience != DeferredQuestion.Audience.ADMIN_QUESTION:
        return True
    if not _is_head_bound(marker) or not _is_head_bound(open_row.dedupe_marker):
        return False
    if open_row.dedupe_marker != marker:
        return owner_ask or open_row.question != text
    if open_row.audience == DeferredQuestion.Audience.ADMIN_QUESTION:
        return False
    return not DeferredQuestion.objects.filter(dedupe_marker=marker, question=text).exists()


def retire_mr_state_question(mr_url: str, *, reason: str) -> None:
    """Mark *mr_url*'s open state question stale, freeing its slot under the cap."""
    question = _open_question(mr_url)
    if question is not None:
        question.mark_stale(reason)


def retire_head_bound_question(mr_url: str, *, reason: str) -> None:
    """Mark *mr_url*'s open head-bound question stale; another caller's untagged question stays open."""
    question = _open_question(mr_url)
    if question is not None and _is_head_bound(question.dedupe_marker):
        question.mark_stale(reason)


def ask_owner_to_post(*, mr_url: str, title: str, head_sha: str, reason: str) -> DeferredQuestion | None:
    """Put a refused review request to the owner once per head."""
    card = QuestionCard(
        about=_subject(mr_url, title),
        decision=AdminDecision.PUBLIC_POST,
        checked=("The review request was refused before it was posted.",),
        blocker="Only the owner can approve a post made in their name.",
        why=_POST_WHY,
        options=_POST_OPTIONS,
    ).with_quote(owner_question_text(mr_url), title)
    return ask_mr_state(mr_url=mr_url, reason=reason, options=REVIEW_REQUEST_OPTIONS, head_sha=head_sha, owner=card)


def declines_the_post(answer: DeferredQuestion | None) -> bool:
    """Whether the owner's answer at a head is anything but "Post the review request": it holds the post there."""
    return answer is not None and option_label(answer.answer_text).casefold() != POST_REVIEW_REQUEST.casefold()


def owner_answer_at_head(mr_url: str, *, head_sha: str) -> DeferredQuestion | None:
    """The owner's own answer, on an owner channel, to the owner question about *mr_url* at *head_sha*."""
    return _answered_at(mr_url, head_sha=head_sha, owner_only=True)


def _answered_at(mr_url: str, *, head_sha: str, owner_only: bool) -> DeferredQuestion | None:
    answered = DeferredQuestion.objects.filter(
        dedupe_marker=mr_state_marker(mr_url, head_sha=head_sha), answered_at__isnull=False
    )
    if owner_only:
        answered = answered.filter(
            audience=DeferredQuestion.Audience.ADMIN_QUESTION, resolved_via__in=DeferredQuestion.OWNER_CHANNELS
        )
    return answered.first()


def _open_question(mr_url: str) -> DeferredQuestion | None:
    scope = mr_state_marker(mr_url)
    return (
        DeferredQuestion.pending()
        .filter(Q(dedupe_marker=scope) | Q(dedupe_marker__startswith=f"{scope}{_HEAD_SEPARATOR}"))
        .first()
    )


def _is_head_bound(marker: str) -> bool:
    return _HEAD_SEPARATOR in marker


def _question_text(*, mr_url: str, reason: str, head_sha: str) -> str:
    subject = f"{mr_url} {head_tag(head_sha)}" if head_sha else mr_url
    return f"I cannot determine the state of {subject} — {reason} How should I treat it?"


def owner_question_text(mr_url: str) -> str:
    """The owner card's question about *mr_url*."""
    return f"How should I treat <{mr_url}|this pull request>?"


def _options_json(options: Sequence[str]) -> str:
    return json.dumps([{"label": option} for option in options]) if options else ""
