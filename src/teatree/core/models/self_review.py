"""An author's pre-PR self-review verdict, read back from the reviewing attempt that returned it.

No pull request exists yet, so no ``ReviewVerdict`` row can hold it: ``TaskAttempt.result``
already persists the returned ``review_verdict``, and the newest one of the current delivery
cycle governs.
"""

import enum
import logging
import re
from dataclasses import dataclass, field, replace
from datetime import datetime
from hashlib import sha256
from typing import TYPE_CHECKING, NamedTuple, cast

from django.apps import apps

from teatree.core.modelkit.answer_text import FINDING_NOT_REAL
from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.modelkit.phases import phase_spellings
from teatree.core.modelkit.project_repo_identity import ProjectRepoIdentity, project_repo_identity_for_ticket
from teatree.core.models.blocked_step import BlockedCause, BlockKey
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.errors import InvalidTransitionError, SelfReviewReworkRefusedError
from teatree.core.models.finding_standard import (
    PLANNING_BASIS,
    cites_the_unopened_merge_request,
    is_blocking,
    none_blocking,
    rests_only_on,
)
from teatree.core.models.pull_request import PullRequest
from teatree.core.models.review_checkout import gate_review_reason
from teatree.core.models.review_verdict import Finding, ReviewVerdict
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_checkouts import CheckoutHeadReader
from teatree.git_sha import is_commit_prefix

if TYPE_CHECKING:
    from collections.abc import Collection, Iterable, Iterator, Mapping

    from teatree.core.managers import TaskQuerySet
    from teatree.core.models.task import Task
    from teatree.core.models.worktree import Worktree

_REASON_CAP = 16_000
_ELISION_ROOM = 120
_ABBREVIATED_SHA = re.compile(r"[0-9a-f]{7,40}")
_FULL_SHA = re.compile(r"[0-9a-f]{40}")
REVIEWED_HEADS_KEY = "reviewed_heads"
#: Reviews the pre-open gate queues for one ticket, repo and head before it stops queueing.
MAX_GATE_REVIEWS_PER_HEAD = 2

type FindingKey = tuple[str, str]


@dataclass(frozen=True, slots=True)
class HeldFinding:
    finding: Finding
    failure_scenario: str = ""

    @classmethod
    def from_dict(cls, raw: "Mapping[str, object]") -> "HeldFinding":
        return cls(Finding.from_dict(raw), str(raw.get("failure_scenario") or "").strip())

    @property
    def key(self) -> FindingKey:
        """What a finding keeps at a later head: its line moves with the code, its file and words do not."""
        return self.finding.file.strip(), " ".join(self.finding.summary.split()).casefold()

    def render(self) -> str:
        line = f"- {self.finding.describe()}"
        return f"{line}\n  failure scenario: {self.failure_scenario}" if self.failure_scenario else line


#: What earlier cards of the repeated-blocker question were keyed by; a stored answer to one is still read.
REPEAT_MARKER_PREFIX = "self-review-repeat:"
REPEAT_SUBJECT = "a blocking finding that came back after a completed fix"


def repeat_occurrence(review: "SelfReview") -> str:
    """What tells one repeated-blocker question from the next: the blocking findings the review names."""
    return sha256(repr(sorted(review.blocking_keys)).encode()).hexdigest()[:32]


@dataclass(frozen=True, slots=True)
class JudgedKeys:
    """The finding keys one earlier verdict of the cycle judged, with the attempt and head that judged them."""

    attempt_pk: int
    reviewed_sha: str
    keys: frozenset[FindingKey]


@dataclass(frozen=True, slots=True)
class SelfReview:
    task_pk: int
    verdict: str
    reviewed_sha: str
    findings: tuple[HeldFinding, ...]
    reviewed_heads: tuple[tuple[str, str], ...] = ()
    answered: frozenset[FindingKey] = frozenset()
    answered_at: str = ""
    dismissed: bool = False
    settled: frozenset[FindingKey] = frozenset()
    nits_settled: frozenset[FindingKey] = frozenset()
    #: How the ticket spells its repos as compared; ``reviewed_heads`` is keyed in that spelling.
    repo_identity: ProjectRepoIdentity = field(default=ProjectRepoIdentity({}), compare=False)

    @classmethod
    def from_result(cls, task_pk: int, result: object) -> "SelfReview | None":
        """The verdict *result* returned, or ``None`` — a run parked for user input concluded nothing."""
        if not isinstance(result, dict) or result.get("needs_user_input") is True:
            return None
        returned = result.get("review_verdict")
        if not isinstance(returned, dict):
            return None
        rows = returned.get("findings")
        returned_findings = (
            tuple(HeldFinding.from_dict(row) for row in rows if isinstance(row, dict)) if isinstance(rows, list) else ()
        )
        findings = tuple(held for held in returned_findings if not cites_the_unopened_merge_request(held.finding))
        verdict = str(returned.get("verdict", "")).strip().lower()
        if (
            verdict == ReviewVerdict.Verdict.HOLD
            and returned_findings
            and none_blocking(held.finding for held in findings)
        ):
            verdict = ReviewVerdict.Verdict.MERGE_SAFE
        return cls(
            task_pk=task_pk,
            verdict=verdict,
            reviewed_sha=str(returned.get("reviewed_sha") or "").strip().lower(),
            findings=findings,
            reviewed_heads=_heads_per_repo(returned.get(REVIEWED_HEADS_KEY)),
        )

    @classmethod
    def of_task(cls, task: "Task") -> "SelfReview | None":
        return next(cls._newest_first(task.ticket, tasks=type(task).objects.filter(pk=task.pk)), None)

    @classmethod
    def latest_for(cls, ticket: Ticket) -> "SelfReview | None":
        return next(cls._current_cycle(ticket), None)

    @classmethod
    def newest_at(cls, ticket: Ticket, head: str, *, repo: str = "") -> "SelfReview | None":
        """The current cycle's newest self-review of *repo*'s tree at *head*, whatever its verdict.

        A review of an earlier head counts when *head* only merged the target branch into the patch it judged.
        """
        return next(
            (
                review
                for review in cls._current_cycle(ticket)
                if review.judged(head, repo=repo) or review.follows_its_patch_to(ticket, head, repo=repo)
            ),
            None,
        )

    @classmethod
    def owed_before_open(cls, ticket: Ticket, head: str, *, repo: str = "", queue_review: bool = True) -> str:
        """Why *ticket*'s MR in *repo* may not open at *head* yet; ``""`` once that head is reviewed.

        Queues the review that clears it, at most ``MAX_GATE_REVIEWS_PER_HEAD`` times per repo and head.
        """
        if ticket.role != Ticket.Role.AUTHOR:
            return ""
        if not head:
            return "Code review owed: the head to ship could not be read, so no code review can be matched to it."
        review = cls.newest_at(ticket, head, repo=repo)
        if review is not None and review.passed:
            return ""
        if review is not None and review.requires_new_head:
            held = review.verdict.upper() if review.holds_on_a_blocker else "left code nits"
            return (
                f"Code review {held} at {head[:12]} (reviewing task {review.task_pk}): "
                "its rework clears it, the MR does not open."
            )
        if not queue_review:
            return f"Code review owed at {head[:12]}: the MR opens once a merge_safe code review of that head exists."
        return queue_review_of(ticket, head, repo).message

    @classmethod
    def owed_at_checkout(cls, ticket: Ticket, checkout: "Worktree | None", *, queue_review: bool = True) -> str:
        """:meth:`owed_before_open` at the head of *checkout*, the checkout the ship pushes; no checkout has no head."""
        head, repo = CheckoutHeadReader.read(checkout)
        return cls.owed_before_open(ticket, head, repo=repo, queue_review=queue_review)

    @classmethod
    def open_hold_for(cls, ticket: Ticket, *, head: str = "") -> "SelfReview | None":
        """The current cycle's newest self-review when it is a HOLD its rework has not yet cleared.

        Given *head*, a HOLD that judged another tree is stale: the head moved, so a fresh review is owed instead.
        """
        review = cls.latest_for(ticket)
        if review is None or not review.requires_new_head:
            return None
        return None if head and not review.judged(head) else review

    @classmethod
    def newest_holds(cls, ticket: Ticket) -> "list[SelfReview]":
        """Each reviewing task's newest verdict in this delivery cycle that holds on a blocker: one per rework lap."""
        newest: dict[int, SelfReview] = {}
        for review in cls._current_cycle(ticket):
            newest.setdefault(review.task_pk, review)
        return [review for review in newest.values() if review.holds_on_a_blocker]

    @classmethod
    def held_for_rework(cls, ticket: Ticket) -> "SelfReview":
        """The HOLD a ticket parked past it still owes its rework, else refuse naming why."""
        if ticket.role != Ticket.Role.AUTHOR:
            msg = f"ticket {ticket.pk} is a reviewer ticket; only an author's own code review holds its branch"
            raise SelfReviewReworkRefusedError(msg, hint="Run rework-hold on the author ticket that owns the branch.")
        if ticket.state not in {Ticket.State.TESTED, Ticket.State.SELF_REVIEWED}:
            msg = f"ticket {ticket.pk} is {ticket.state}; a HOLD is reworked only at tested or self_reviewed"
            raise SelfReviewReworkRefusedError(msg, hint="Let the ticket reach its code review first.")
        if pr := PullRequest.objects.live().filter(ticket=ticket).values_list("url", flat=True).first():
            msg = f"ticket {ticket.pk} has an open pull request ({pr})"
            raise SelfReviewReworkRefusedError(msg, hint=OPEN_PR_HINT)
        review = cls.open_hold_for(ticket)
        if review is None:
            msg = f"ticket {ticket.pk}'s latest code review is not a HOLD; there is nothing to rework"
            raise SelfReviewReworkRefusedError(msg, hint="A merge_safe code review lets the ticket ship as it is.")
        return review

    @classmethod
    def _current_cycle(cls, ticket: Ticket) -> "Iterator[SelfReview]":
        if ticket.role != Ticket.Role.AUTHOR:
            return iter(())
        return cls._newest_first(ticket)

    @classmethod
    def _cycle_reviews(cls, ticket: Ticket) -> "TaskQuerySet[Task]":
        reviews = ticket.tasks.completed_in_phase("reviewing")
        if (cycle_start := _delivery_cycle_start(ticket)) is not None:
            reviews = reviews.filter(attempts__started_at__gt=cycle_start)
        return reviews

    @classmethod
    def _reworked_rounds(
        cls, ticket: Ticket, cycle_tasks: "TaskQuerySet"
    ) -> "tuple[list[JudgedKeys], list[JudgedKeys]]":
        from teatree.core.models.self_review_nits import code_nit_keys

        reworked = ticket.tasks.completed_in_phase("coding").values("parent_task_id")
        blockers: list[JudgedKeys] = []
        nits: list[JudgedKeys] = []
        for attempt_pk, review in cls._recorded(cycle_tasks.filter(pk__in=reworked)):
            if keys := review.blocking_keys:
                blockers.append(JudgedKeys(attempt_pk, review.reviewed_sha, keys))
            if keys := code_nit_keys(review.findings):
                nits.append(JudgedKeys(attempt_pk, review.reviewed_sha, keys))
        return blockers, nits

    @classmethod
    def _newest_first(cls, ticket: Ticket, *, tasks: "TaskQuerySet[Task] | None" = None) -> "Iterator[SelfReview]":
        from teatree.core.models.self_review_nits import with_nits_settled

        cycle_tasks = cls._cycle_reviews(ticket)
        reworked, nit_rounds = cls._reworked_rounds(ticket, cycle_tasks)
        cycle = list(cls._recorded(cycle_tasks))
        rated_low = [
            JudgedKeys(attempt_pk, review.reviewed_sha, keys)
            for attempt_pk, review in cycle
            if (keys := frozenset(held.key for held in review.findings) - review.blocking_keys)
        ]
        identity = project_repo_identity_for_ticket(ticket)
        return (
            with_nits_settled(
                _spelled_as(review, identity)
                .settled_by(rated_low, ticket, attempt_pk=attempt_pk)
                .with_answers_from(reworked, ticket, attempt_pk=attempt_pk),
                nit_rounds,
                ticket,
                attempt_pk=attempt_pk,
            )
            for attempt_pk, review in (cycle if tasks is None else cls._recorded(tasks))
        )

    @classmethod
    def _recorded(cls, tasks: "TaskQuerySet[Task]") -> "Iterator[tuple[int, SelfReview]]":
        rows = (
            apps.get_model("core", "TaskAttempt")
            .objects.effective()
            .filter(task__in=tasks, error="", result__has_key="review_verdict")
            .order_by("-pk")
            .values_list("task_id", "pk", "result")
        )
        recorded = cast("Iterable[tuple[int, int, object]]", rows)
        return (
            (attempt_pk, review)
            for task_pk, attempt_pk, result in recorded
            if (review := cls.from_result(task_pk, result)) is not None
        )

    def settled_by(self, rated_low: "Collection[JudgedKeys]", ticket: Ticket, *, attempt_pk: int) -> "SelfReview":
        """This review with the blockers an earlier verdict of the cycle already judged not blocking.

        A finding is judged once per ticket: it re-opens only when the diff since that verdict changed its file.
        """
        stands = get_resolver("self_review_answer_stands")
        settled = frozenset(
            key
            for judged in rated_low
            if judged.attempt_pk < attempt_pk
            for key in judged.keys & self.blocking_keys
            if stands(ticket, judged.reviewed_sha, self.reviewed_sha, [key[0]])
        )
        if not settled:
            return self
        cleared = self.verdict == ReviewVerdict.Verdict.HOLD and settled == self.blocking_keys
        return replace(self, settled=settled, verdict=ReviewVerdict.Verdict.MERGE_SAFE if cleared else self.verdict)

    def with_answers_from(self, reworked: "Collection[JudgedKeys]", ticket: Ticket, *, attempt_pk: int) -> "SelfReview":
        """This review with the blocking findings an earlier head's completed rework already answered once.

        An answer counts when this head descends from the answered one with no cited file changed in between.
        The review stays a hold: a blocker named twice is the admin's to dismiss, never the rule's.
        """
        stands = get_resolver("self_review_answer_stands")
        repeats = [
            (hold.reviewed_sha, repeated)
            for hold in reworked
            if hold.attempt_pk < attempt_pk
            and hold.reviewed_sha != self.reviewed_sha
            and (repeated := hold.keys & self.blocking_keys)
            and stands(ticket, hold.reviewed_sha, self.reviewed_sha, sorted({file for file, _ in repeated}))
        ]
        if not repeats:
            return self
        seen = replace(
            self, answered=frozenset(key for _, repeated in repeats for key in repeated), answered_at=repeats[0][0]
        )
        return replace(seen, dismissed=seen.repeats_a_reworked_blocker and seen.admin_chose(ticket, FINDING_NOT_REAL))

    def repeat_marker(self, ticket: Ticket) -> str:
        return self._repeat_key(ticket).marker(repeat_occurrence(self))

    @staticmethod
    def _repeat_key(ticket: Ticket) -> BlockKey:
        return BlockKey(ticket.pk, BlockedCause.GUARD_DECISION, ticket.overlay, REPEAT_SUBJECT)

    def admin_chose(self, ticket: Ticket, answer: str) -> bool:
        markers = [
            *self._repeat_key(ticket).markers(repeat_occurrence(self)),
            f"{REPEAT_MARKER_PREFIX}{ticket.pk}:{repeat_occurrence(self)}",
        ]
        return DeferredQuestion.answered_by_admin([answer]).filter(dedupe_marker__in=markers).exists()

    @property
    def repeats_a_reworked_blocker(self) -> bool:
        """Whether every open blocker this hold names was named at an earlier head whose rework a coder completed."""
        return bool(self._open_keys) and self._open_keys <= self.answered

    @property
    def blocking_keys(self) -> frozenset[FindingKey]:
        return frozenset(held.key for held in self.findings if is_blocking(held.finding))

    @property
    def _open_nits(self) -> tuple[HeldFinding, ...]:
        """The code nits the run still fixes before the push."""
        from teatree.core.models.self_review_nits import is_open_nit

        return tuple(held for held in self.findings if is_open_nit(held, self.nits_settled))

    @property
    def _open_nit_keys(self) -> frozenset[FindingKey]:
        return frozenset(held.key for held in self._open_nits)

    @property
    def _open_keys(self) -> frozenset[FindingKey]:
        """The blockers no earlier verdict of the cycle already judged not blocking."""
        return self.blocking_keys - self.settled

    @property
    def holds_on_a_blocker(self) -> bool:
        """Whether this review names an unanswered blocker, or is a bare HOLD."""
        if self._open_keys:
            return self.verdict in {ReviewVerdict.Verdict.HOLD, ReviewVerdict.Verdict.UNVERIFIED} and not self.dismissed
        return self.verdict == ReviewVerdict.Verdict.HOLD

    @property
    def requires_new_head(self) -> bool:
        """Whether only a coder's commit clears this review: it holds on a blocker, or names a code nit still open."""
        return self.holds_on_a_blocker or bool(self._open_nit_keys)

    @property
    def is_hold(self) -> bool:
        return self.requires_new_head or self.verdict == ReviewVerdict.Verdict.UNVERIFIED

    @property
    def passed(self) -> bool:
        return not self.is_hold

    @property
    def is_planning_hold(self) -> bool:
        return self.requires_new_head and rests_only_on((held.finding for held in self.findings), (PLANNING_BASIS,))

    def head_of(self, repo: str) -> str:
        if not repo or not self.reviewed_heads:
            return self.reviewed_sha
        return dict(self.reviewed_heads).get(self.repo_identity.canonical(repo), "")

    def follows_its_patch_to(self, ticket: Ticket, head: str, *, repo: str = "") -> bool:
        reviewed = self.head_of(repo)
        return _ABBREVIATED_SHA.fullmatch(reviewed) is not None and bool(
            get_resolver("self_review_carried")(ticket, repo, reviewed, head)
        )

    def judged(self, head: str, *, repo: str = "") -> bool:
        """Whether this review judged *repo*'s tree at *head*; an envelope may carry an abbreviated sha.

        An explicit per-repository review covers only the repositories it names.
        """
        reviewed = self.head_of(repo)
        heads = (reviewed,) if repo else (reviewed, *(sha for _, sha in self.reviewed_heads))
        return any(is_commit_prefix(sha, head) for sha in heads)

    def rework_reason(self) -> str:
        header = (
            f"Code review {self.verdict.upper()} at {self.reviewed_sha or 'an unrecorded head'} "
            f"(reviewing task {self.task_pk}): fix every finding below on this ticket branch; commit, run the tests. "
            "Testing and a fresh code review follow automatically; do not open a PR."
        )
        return "\n".join([header, *self.rendered_findings(budget=_REASON_CAP - len(header) - _ELISION_ROOM)])

    def rendered_findings(self, *, budget: int) -> list[str]:
        """One block per blocking finding, then per code nit still open, within *budget* characters."""
        open_nits = self._open_nits
        to_fix = [held for held in self.findings if is_blocking(held.finding) or held in open_nits]
        if not to_fix:
            return [f"- no finding to fix returned; read reviewing task {self.task_pk}'s result"]
        lines: list[str] = []
        for index, held in enumerate(to_fix):
            block = held.render()
            budget -= len(block) + 1
            if budget < 0:
                elided = len(to_fix) - index
                lines.append(f"- {elided} more finding(s) elided; read reviewing task {self.task_pk}'s result")
                break
            lines.append(block)
        if left := len(self.findings) - len(to_fix):
            lines.append(f"- {left} other finding(s) are left out of this fix: change no code for them")
        return lines


OPEN_PR_HINT = (
    "A pre-ship HOLD still routes its findings to a coding task on its own; this verb supersedes "
    "the ticket's active tasks, so it stays out of an open PR's delivery."
)


class ReviewQueueing(enum.Enum):
    QUEUED = "queued"
    REUSED = "reused"
    CAPPED = "capped"
    REFUSED = "refused"


class QueuedReview(NamedTuple):
    outcome: ReviewQueueing
    message: str

    @property
    def log_level(self) -> int:
        """A review that is now queued or already running is routine; one nobody will run is worth a warning."""
        return logging.INFO if self.outcome in {ReviewQueueing.QUEUED, ReviewQueueing.REUSED} else logging.WARNING


def queue_review_of(ticket: Ticket, head: str, repo: str = "") -> QueuedReview:
    reason = gate_review_reason(head, repo)
    status = ticket.tasks.model.Status
    finished = (
        ticket.tasks.filter(phase__in=phase_spellings("reviewing"), execution_reason__contains=reason)
        .exclude(status__in=[status.PENDING, status.CLAIMED])
        .count()
    )
    if finished >= MAX_GATE_REVIEWS_PER_HEAD:
        return QueuedReview(
            ReviewQueueing.CAPPED,
            f"Code review owed at {head[:12]}: {finished} reviewing task(s) queued for that head returned "
            "no verdict on it, so no further review is queued; the MR does not open.",
        )
    try:
        minted = ticket.mint_review(reason=reason)
    except InvalidTransitionError as exc:
        return QueuedReview(
            ReviewQueueing.REFUSED,
            f"Code review owed at {head[:12]}, and its reviewing task could not be queued: {exc}",
        )
    return QueuedReview(
        ReviewQueueing.REUSED if minted.outcome == "in_flight" else ReviewQueueing.QUEUED,
        f"Code review owed at {head[:12]}: reviewing task {minted.task.pk} reviews that head, "
        "and the MR opens once it returns merge_safe.",
    )


def _spelled_as(review: SelfReview, identity: ProjectRepoIdentity) -> SelfReview:
    """*review* with its per-repo heads keyed the way *identity* compares repos."""
    return replace(
        review, repo_identity=identity, reviewed_heads=tuple(identity.heads(dict(review.reviewed_heads)).items())
    )


def _heads_per_repo(raw: object) -> tuple[tuple[str, str], ...]:
    if not isinstance(raw, dict):
        return ()
    named = ((str(repo).strip(), str(sha).strip().lower()) for repo, sha in raw.items())
    return tuple((repo, sha) for repo, sha in named if repo and _FULL_SHA.fullmatch(sha))


def _delivery_cycle_start(ticket: Ticket) -> datetime | None:
    """When the ticket last left a shipped state: self-reviews before it judged an earlier delivery."""
    shipped = Ticket.completable_states() | Ticket.merged_states()
    return (
        ticket.transitions.filter(from_state__in=shipped)
        .exclude(to_state__in=shipped)
        .order_by("-created_at", "-pk")
        .values_list("created_at", flat=True)
        .first()
    )
