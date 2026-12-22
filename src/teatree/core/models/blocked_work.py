"""The blocked-work list: every ticket a blocked step set aside, what blocks it, since when and what ends it."""

import importlib
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from django.db import transaction

from teatree.core.modelkit import checkout_tree
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models.blocked_step import MARKER_PREFIX, UNBLOCKS, BlockedCause, request_landing, set_aside_cards
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.newest_task import newest_of
from teatree.core.models.owner_card_subject import ticket_title
from teatree.core.models.question_actions import delegated_refusal
from teatree.core.models.task import Task
from teatree.core.models.task_attempt import TaskAttempt
from teatree.core.models.ticket import Ticket
from teatree.core.worktree.venue import VenueObservation, observe
from teatree.utils import git_run
from teatree.utils.run import CommandFailedError

_CAUSE_FIELD = 2
#: How long a card stays dismissed or unanswered-without-effect before the chase raises it again.
CHASE_AFTER = timedelta(days=1)
_SAVED = "work saved on the forge"
_NOT_SAVED = "work not read back from the forge yet"
_NO_CHECKOUT = "no checkout is left to save"
_RECOVERY_UNBLOCKS = "its cause is fixed or an admin retires it"
REFUSED_KEY = "fresh_start_refused"


@dataclass(frozen=True, slots=True)
class BlockedWork:
    question: DeferredQuestion
    task: Task
    blocks: str
    since: datetime
    unblocks: str

    @property
    def ticket(self) -> Ticket:
        return self.task.ticket

    @property
    def needs_own_answer(self) -> bool:
        """Whether only the admin's own tap may settle the card: an agent's answer for them is refused."""
        return delegated_refusal(self.question) is not None

    @property
    def refused(self) -> str:
        """Why the last fresh start of this ticket was refused, in words, or ``""``."""
        return str(self.question.evidence.get(REFUSED_KEY, ""))

    def work(self) -> str:
        """Whether the ticket's work is on the forge, in words; reads the checkouts, so ask only when it is shown."""
        return work_words(self.ticket) or _NOT_SAVED

    def line(self) -> str:
        """One card sentence: the ticket as a link, since when, what blocks it, what ends it and where its work is."""
        url = self.ticket.issue_url if self.ticket.issue_url.startswith(("https://", "http://")) else ""
        title = ticket_title(self.ticket) or "An untitled ticket"
        blocks = self.blocks.rstrip(".")
        link = CardSubject.issue(url, title).link()
        return f"{link}, blocked since {self.since:%d %b}: {blocks}; ends when {self.unblocks}; {self.work()}."


def _checkout_paths(ticket: Ticket) -> list[str]:
    rows = ticket.worktrees.order_by("pk")
    return [
        row.worktree_path
        for row in rows
        if row.worktree_path and observe(Path(row.worktree_path)) is not VenueObservation.ABSENT
    ]


def _saved_copies(ticket: Ticket) -> list[str]:
    attempts = TaskAttempt.objects.filter(task__ticket=ticket).exclude(kept_ref="").exclude(pushed_sha="")
    return list(attempts.order_by("-pk").values_list("pushed_sha", flat=True))


def _saved_at(path: str, ticket: Ticket) -> str:
    """The commit proving everything in *path* is on the forge, else ``""``.

    A clean checkout is saved when its head sits under a remote ref or under a saved copy the forge read back. A
    checkout with a change or an untracked file is saved only when a read-back copy holds exactly its working tree.
    A checkout git or this process cannot read is not saved.
    """
    repo = Path(path)
    head = git_run.run(repo=path, args=["rev-parse", "--verify", "--quiet", "HEAD"])
    if not head:
        return ""
    copies = _saved_copies(ticket)
    try:
        dirty = checkout_tree.is_dirty(repo)
    except CommandFailedError:
        return ""
    if dirty:
        tree = checkout_tree.working_tree(repo, head)
        held = (sha for sha in copies if tree and git_run.run(repo=path, args=["rev-parse", f"{sha}^{{tree}}"]) == tree)
        return next(held, "")[:8]
    if git_run.run(repo=path, args=["branch", "--remotes", "--contains", head]):
        return head[:8]
    covering = (
        sha
        for sha in copies
        if git_run.run_with_status(repo=path, args=["merge-base", "--is-ancestor", head, sha]).returncode == 0
    )
    return next(covering, "")[:8]


def work_words(ticket: Ticket) -> str:
    """The words saying the ticket's work is on the forge, ``""`` while a checkout holds a head the forge lacks."""
    paths = _checkout_paths(ticket)
    if not paths:
        return _NO_CHECKOUT
    saved = [_saved_at(path, ticket) for path in paths]
    return _SAVED if all(saved) else ""


def retire_may_proceed(ticket: Ticket) -> bool:
    """A ticket is retired only on proof its work is on the forge, or that no checkout is left; else it is asked for."""
    if work_words(ticket):
        return True
    if (task := newest_of(ticket.tasks.all())) is not None:
        request_landing(task)
    return False


def _unblocks(question: DeferredQuestion) -> str:
    if not question.dedupe_marker.startswith(MARKER_PREFIX):
        return _RECOVERY_UNBLOCKS
    return UNBLOCKS[BlockedCause(question.dedupe_marker.split(":")[_CAUSE_FIELD])]


def _blocks(question: DeferredQuestion) -> str:
    evidence = question.evidence if isinstance(question.evidence, dict) else {}
    return str(evidence.get("blocker") or evidence.get("failure") or "")


def blocked_work() -> list[BlockedWork]:
    """Every ticket set aside by an open card, oldest first."""
    cards = set_aside_cards().select_related("parked_task__ticket").order_by("created_at", "pk")
    return [
        BlockedWork(
            question=card,
            task=card.parked_task,
            blocks=_blocks(card),
            since=card.created_at,
            unblocks=_unblocks(card),
        )
        for card in cards
        if card.parked_task is not None
    ]


def reopen(card: DeferredQuestion) -> DeferredQuestion | None:
    """Raise a closed *card* again under its own marker for an admin to settle; ``None`` when it cannot."""
    if (asked := QuestionCard.from_row(card.evidence, card.options_json)) is None:
        return None
    with transaction.atomic():
        DeferredQuestion.objects.filter(pk=card.pk).release_markers()
        return (
            importlib.import_module("teatree.core.asking.ladder")
            .ask(
                card.question,
                card=asked,
                marker=card.dedupe_marker,
                parked_task=card.parked_task,
                task_session=card.task_session,
            )
            .row
        )


def note_refusal(cards: Iterable[DeferredQuestion], why: str) -> None:
    """Say on each card why the last fresh start was refused, so the next list card can tell the admin."""
    for card in cards:
        card.evidence = {**card.evidence, REFUSED_KEY: why}
        card.save(update_fields=["evidence"])


def request_missing_landings(blocked: list[BlockedWork]) -> None:
    """The chase asks again for each blocked ticket whose saved copy is not read back yet; a push in flight is kept."""
    for item in blocked:
        if item.work() == _NOT_SAVED:
            request_landing(item.task)
