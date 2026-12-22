from datetime import datetime
from typing import TYPE_CHECKING, cast

from django.apps import apps
from django.db.models import Max
from django_fsm import can_proceed

from teatree.core.forge_url import PlaceholderRow, is_forge_url, is_loop_row_url, loop_anchor_description
from teatree.core.modelkit.phases import normalize_phase, phase_spellings
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models.newest_task import newest_of
from teatree.core.models.shippable_work import worktree_holds_shippable_work
from teatree.core.models.ticket_data import TicketFacet
from teatree.core.models.ticket_number import derive_issue_number
from teatree.core.models.types import SlackAnswerContext
from teatree.utils.standing_conversation import is_standing_conversation_anchor
from teatree.utils.url_slug import is_conversation_anchor, pr_ref_from_url

if TYPE_CHECKING:
    from django.db.models import Manager

    from teatree.core.managers import SessionQuerySet, TaskQuerySet
    from teatree.core.models.pull_request import PullRequest
    from teatree.core.models.task import Task
    from teatree.core.models.task_attempt import TaskAttempt
    from teatree.core.models.thread_binding import ThreadBinding
    from teatree.core.models.ticket import Ticket
    from teatree.core.models.ticket_artifacts import PortResolver, TicketArtifacts
    from teatree.core.models.transition import TicketTransition
    from teatree.core.models.worktree import Worktree


class TicketIntrospectionModel(TicketFacet):  # noqa: PLR0904  # gate-relax[complexity_suppression]: each method is one question about a ticket.
    """Read-only identity, liveness, and diff/artifact introspection over the ticket and its related rows."""

    if TYPE_CHECKING:
        # Reverse accessors Django synthesises at class-prep time from the
        # ``related_name`` on ``Task.ticket`` / ``Session.ticket`` — invisible to a
        # static checker, so declared here. Annotation-only; never evaluated at
        # runtime. Typed as the QUERYSET because each manager is built dynamically
        # via ``Manager.from_queryset(...)``, whose name holds a variable and so
        # cannot appear in a type expression.
        tasks: "TaskQuerySet[Task]"
        sessions: "SessionQuerySet"
        slack_threads: "Manager[ThreadBinding]"

    class Meta:
        abstract = True

    def has_active_work(self) -> bool:
        """True iff this ticket has a LIVE session or an active (pending/claimed) task.

        The single owner of the ticket-liveness rule the reapers and the relocate
        command consult — a busy ticket must never be torn down.

        A session counts as live while it is open AND its last recorded activity
        is inside ``SESSION_STALE_AFTER`` (:meth:`SessionQuerySet.live`).
        The bound is what lets the reapers converge; it cannot mask real in-flight
        work, because the task half below carries no time bound at all.
        """
        if self.sessions.live().exists():  # Django reverse FK
            return True
        # apps.get_model, not a direct import: task.py imports ticket.py at module scope (real cycle).
        task_model = cast("type[Task]", apps.get_model("core", "Task"))
        return self.tasks.filter(status__in=task_model.Status.active()).exists()  # Django reverse FK

    def last_activity_at(self) -> datetime | None:
        attempt_model = cast("type[TaskAttempt]", apps.get_model("core", "TaskAttempt"))
        transition_model = cast("type[TicketTransition]", apps.get_model("core", "TicketTransition"))
        attempt = attempt_model.objects.filter(task__ticket_id=self.pk).aggregate(latest=Max("started_at"))["latest"]
        transition = transition_model.objects.filter(ticket_id=self.pk).aggregate(latest=Max("created_at"))["latest"]
        observed = [stamp for stamp in (attempt, transition) if stamp is not None]
        return max(observed) if observed else None

    def newest_task(self) -> "Task | None":
        """The newest task by creation time, the pk breaking a tie and a missing time counting oldest."""
        return newest_of(self.tasks.all())  # Django reverse FK

    def newest_task_was_cancelled(self) -> bool:
        """True when a human cancelled this ticket's NEWEST task.

        The ONE reading of "an operator said stop", shared by the marker reconciler
        (which releases such a claim as DECLINED rather than the re-claimable
        ABANDONED) and the stuck-ticket drain (which leaves the ticket alone). Two
        opinions here would let one actor undo the other's honoured decision.

        The NEWEST task decides, so anything the pipeline did afterwards — a re-queue,
        a later failure — is the "something changed" that puts the ticket back in play.
        ``SUPERSEDED`` is deliberately not included: that is rework the factory itself
        initiated, so the ticket stays claimable.

        The newest task is ``newest_of``: ``Task.created_at`` is nullable, and a plain DESC
        ordering puts NULLs FIRST on PostgreSQL, so one null-stamped row would decide this.
        """
        newest = self.newest_task()
        return newest is not None and newest.failure_kind == FailureKind.CANCELLED

    def newest_phase_task_was_cancelled(self, phase: str) -> bool:
        latest = newest_of(self.tasks.filter(phase__in=phase_spellings(normalize_phase(phase))))
        return latest is not None and latest.failure_kind == FailureKind.CANCELLED

    def newest_task_recorded_by_hand(self) -> bool:
        latest = self.newest_task()
        return latest is not None and latest.recorded_by_hand()

    @property
    def has_checkout_source(self: "Ticket") -> bool:
        """A repo is attached, or a forge issue (not a PR url) exists for ``workspace ticket`` to attach one from."""
        return bool(self.repos) or (is_forge_url(self.issue_url) and pr_ref_from_url(self.issue_url) is None)

    @property
    def is_settled(self) -> bool:
        """True in a terminal/abandoned state (PR_OPENED/MERGED/DELIVERED/REVIEW_DELIVERED/IGNORED)."""
        return self.state in self._SETTLED_STATES

    def admits_review(self: "Ticket") -> bool:
        """True when a finished review may still advance this ticket — the one test the reviewer mint and reap share."""
        return can_proceed(self.mark_reviewed_externally, check_conditions=False)

    @classmethod
    def phase_producing_state(cls, state: str) -> str:
        """The phase whose successful output IS *state*, or ``""`` for an off-ladder state.

        The inverse of :attr:`_PHASE_PRODUCES_STATE`, read by the cycle-time layer to
        name the phase that occupied a ``from_state -> to_state`` span. Derived rather
        than re-listed so a phase added to the forward map cannot go unnamed here.
        """
        return next((phase for phase, produces in cls._PHASE_PRODUCES_STATE.items() if produces == state), "")

    def has_completed_phase(self: "Ticket", phase: str) -> bool:
        """True when the FSM state has already reached the state *phase* produces.

        A FAILED task for such a phase is SUPERSEDED: the ticket's own FSM advanced
        past that phase's output (an earlier interrupted run left the dead row), so
        re-dispatching or escalating it only floods the away-mode DeferredQuestion
        queue with a question that is already answered by the ticket's state. The
        transient-requeue sweep retires such tasks silently instead of asking the
        owner. An unknown phase, or a state off the linear work ladder
        (REVIEW_REQUESTED/RETRO_RECORDED/…), is conservatively treated as NOT completed —
        the safe default that escalates rather than silently drops a live task.
        """
        produces = self._PHASE_PRODUCES_STATE.get(normalize_phase(phase))
        order = self._WORK_STATE_ORDER
        if produces is None or self.state not in order:
            return False
        if produces == self.State.CODED and self.owes_self_review_rework():
            return False
        return order.index(self.state) >= order.index(produces)

    def owes_self_review_rework(self: "Ticket") -> bool:
        """Whether a held self-review still waits on its rework, so coding is not over at this state."""
        return can_proceed(self.address_self_review)

    def admin_expedited(self) -> bool:
        """Whether an active admin's expedite through teatree is in force.

        It alone overrules a not-wanted verdict or a close hold, and makes the per-CLEAR, SHA-bound merge waiver
        ISSUABLE (§17.4.3 / ``MergeClear.expedite_pending_waived_by``); a due date set on the forge only orders work.
        """
        changes = apps.get_model("core", "TicketPriorityChange").objects.filter(ticket=self)
        return self.pk in changes.admin_expedited_ticket_ids()

    @property
    def ticket_number(self) -> str:
        """Forge issue number derived from ``issue_url``, else the pk (see ``derive_issue_number``).

        Denormalized into the indexed ``issue_number`` column for O(1) resolves;
        this property keeps the pk fallback for rows carrying no forge number.
        """
        return derive_issue_number(self.issue_url) or str(self.pk)

    @property
    def card_description(self) -> str:
        """The label every surface shows for this row: its own description, else what a loop row reads as."""
        return self.short_description or loop_anchor_description(self.issue_url)

    def is_admissible(self) -> bool:
        """Whether intake could ever find this row — a real forge issue with a name.

        Intake discovers candidates from forge queries, so a row whose ``issue_url``
        is blank, a synthetic ``auto:``/loop anchor, or whose remote is gone can
        never be admitted, claimed, or found again. This is the single predicate a
        surface consults before promising the owner that a ticket tracks their
        request: announcing an inadmissible row converts a dropped request into one
        the owner believes is tracked, which is strictly worse than no row at all.
        """
        url = self.issue_url
        if not url or PlaceholderRow.holds(url) or is_loop_row_url(url):
            return False
        return bool(self.short_description) and not self.remote_missing

    def card_source_url(self) -> str:
        """The single live request, then the ticket's forge link, then its most recently recorded request."""
        model = cast("type[PullRequest]", apps.get_model("core", "PullRequest"))
        recorded = model.objects.filter(ticket_id=self.pk)
        live = list(recorded.live().values_list("url", flat=True)[:2])
        if len(live) == 1:
            return live[0]
        if is_forge_url(self.issue_url):
            return self.issue_url
        return recorded.filter(url__startswith="https://").order_by("-pk").values_list("url", flat=True).first() or ""

    def held_title(self) -> str:
        """The issue's title as the factory holds it, else the card label; no forge read."""
        extra = self.extra if isinstance(self.extra, dict) else {}
        return str(extra.get("issue_title") or self.short_description or "").strip()

    def short_description_seed(self, title: str) -> str:
        """The card label a blank ``short_description`` takes from *title*."""
        if not title or self.short_description:
            return ""
        return title[: self.SHORT_DESCRIPTION_MAX_LENGTH]

    def is_conversation(self) -> bool:
        """Whether this is a conversation's bookkeeping row rather than a tracked work item."""
        return is_conversation_anchor(self.issue_url)

    def is_standing_conversation(self) -> bool:
        """Whether this is the one row that hosts every Slack conversation of a phase, each on its own task."""
        return is_standing_conversation_anchor(self.issue_url)

    def owes_no_work(self) -> bool:
        """Whether this conversation row was opened by a message recorded as asking for nothing to be built.

        The standing row owes nothing itself: each message's request, and the work it became, is on its task.
        """
        if self.is_standing_conversation():
            return True
        return self.is_conversation() and self.slack_answer_context().get("implies_work") is False

    def recorded_request(self) -> str:
        """All an unfindable row still holds — the request text, else its card label.

        A row intake cannot reach is the only surviving record of what someone asked
        for, so every surface that reports one has to show that text or the report
        names a number nobody can act on.
        """
        recorded = str(self.slack_answer_context().get("question") or "")
        return recorded or self.short_description or "(no recorded text)"

    def work_placed_elsewhere(self) -> bool:
        """Whether this conversation row already recorded the findable row it became.

        A Slack lane's bookkeeping row is non-admissible by design, so admissibility alone
        cannot tell a dropped request from a handled one — this stamp is the difference.
        """
        return bool(self.slack_answer_context().get("work_issue_url"))

    def slack_answer_context(self) -> SlackAnswerContext:
        extra = self.extra if isinstance(self.extra, dict) else {}
        origin = extra.get("slack_answer")
        return cast("SlackAnswerContext", origin) if isinstance(origin, dict) else SlackAnswerContext()

    def has_shippable_diff(self) -> bool:
        """Return True iff at least one worktree holds work to ship, committed or not.

        Used by ``review()`` to skip auto-scheduling shipping when there is
        nothing to ship — typically meta-tracker tickets whose work already
        landed via sibling PRs. A held review refuses auto-scheduling;
        manual ``ship()`` clears the hold.
        """
        worktree_model = cast("type[Worktree]", apps.get_model("core", "Worktree"))
        return any(worktree_holds_shippable_work(wt) for wt in worktree_model.objects.filter(ticket=self))

    def artifacts(self: "Ticket", *, port_resolver: "PortResolver | None" = None) -> "TicketArtifacts":
        """Read-only artifact-discovery aggregation — see ``ticket_artifacts``."""
        from teatree.core.models.ticket_artifacts import collect_ticket_artifacts

        return collect_ticket_artifacts(self, port_resolver=port_resolver)
