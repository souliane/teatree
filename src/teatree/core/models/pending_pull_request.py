"""The durable obligation an ``ensure-pr`` deferral leaves behind.

``ensure-pr`` runs in the git PRE-push hook, where the remote ref is absent (a first
push) or still lags the in-flight push. Creating the PR there aborts the very push that
would make it creatable, so the create is deferred. Git has no client-side post-push
hook to drain it, so a deferral owes a row here.
:class:`~teatree.loop.scanners.pending_pr.PendingPrDrainScanner` re-runs the idempotent
``ensure-pr`` path once per dispatch tick and discharges the row when the PR exists (or
the branch turns out to need none); a row that survives :data:`MAX_DRAIN_ATTEMPTS`
drains is a LOUD ``t3 doctor check`` FAIL, never a silent retry, and ``t3 <overlay> pr
discharge-pending <id>`` is the operator's escape hatch when a branch genuinely needs no
PR.

``spec`` is the ``PullRequestSpec`` the deferring caller had already built. It is
DIAGNOSTIC only — the drain re-runs the whole ``ensure-pr`` path, which rebuilds
the spec from the worktree, so a stored one is never replayed. What it buys is a
doctor FAIL that names the intended PR (:attr:`PendingPullRequest.intended_title`)
instead of a bare branch. It stays empty when the deferral preceded the spec.

The same module holds :class:`EscalationRequest`, the other obligation the loop owes: to put something in front of
the owner. A stuck-pull-request card is composed by a Task, an unaudited-merge alert is worded in the loop,
and either way the row records the attempts, the last error and when the next try is due, so a failing model lane
costs one try an hour and turns ``t3 doctor check`` red instead of silently losing the obligation.
"""

from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar, TypedDict

from django.db import models
from django.utils import timezone

from teatree.core.models.task import Task

#: Failed drains an obligation may accumulate before the doctor calls it stuck. The
#: dispatch loop ticks every 5 minutes — a quarter-hour past the in-flight push.
MAX_DRAIN_ATTEMPTS = 3

#: The two answers a ``pending-pr-stuck`` card offers, however the card is raised. ``stuck_pr_notice``'s
#: ``discharge_stopped`` and ``release_undecided`` read the owner's tap by these exact strings, so a
#: composed card must show them verbatim.
KEEP_TRYING = "Keep trying"
STOP_REMINDING = "Stop reminding"


class SerializedPrSpec(TypedDict):
    """A ``PullRequestSpec`` as it round-trips through the ``spec`` JSON column.

    Declared here rather than imported: ``teatree.core.models`` is a leaf under
    ``teatree.core.backend_protocols``, so the model layer cannot reach the
    dataclass. Field parity with it is pinned by the model's own test.
    """

    repo: str
    branch: str
    title: str
    description: str
    target_branch: str
    labels: list[str]
    assignee: str
    reviewers: list[str]
    draft: bool


def settles_obligation(result: Mapping[str, object]) -> bool:
    """An ``ensure-pr`` result that neither owes nor errored answers the branch for good."""
    return not (result.get("owed") or result.get("error"))


class RelativeRepoPathError(ValueError):
    def __init__(self, repo_path: str) -> None:
        super().__init__(
            f"repo_path must be absolute (got {repo_path!r}) — a relative path names "
            f"a different checkout for every reader of the obligation",
        )


class PendingPullRequestManager(models.Manager["PendingPullRequest"]):
    def owe(
        self,
        *,
        repo_path: str,
        branch: str,
        reason: str,
        spec: SerializedPrSpec | None = None,
        review_destination: str = "",
    ) -> "PendingPullRequest":
        """Record (or refresh) the PR owed for *branch*, keyed on ``(repo_path, branch)``.

        ``repo_path`` must be ABSOLUTE: the row is written by the pre-push hook in
        the worktree's cwd and read back by the dispatch loop and the doctor in
        theirs, so a relative path would name a different checkout on every read.

        A re-deferral updates what is owed but never resets ``drain_attempts``:
        the counter is what ages the obligation into a doctor FAIL, so a branch
        that re-defers every tick must not look permanently fresh.
        """
        if not Path(repo_path).is_absolute():
            raise RelativeRepoPathError(repo_path)
        if review_destination:
            row, _ = self.update_or_create(
                repo_path=repo_path,
                branch=branch,
                defaults={"reason": reason, "review_destination": review_destination, "review_sha": ""},
            )
            return row
        row, created = self.get_or_create(
            repo_path=repo_path,
            branch=branch,
            defaults={"reason": reason, "spec": spec or {}},
        )
        if created:
            return row
        row.reason = reason
        if spec:
            row.spec = spec
        row.save(update_fields=["reason", "spec"])
        return row

    def discharge(self, *, repo_path: str, branch: str, unbound_only: bool = False) -> None:
        """Retire the row for *branch*; a branch that owes nothing costs a read, never a write."""
        owed = self.filter(repo_path=repo_path, branch=branch)
        if unbound_only:
            owed = owed.filter(review_destination="")
        if owed.exists():
            owed.delete()

    def retire_absent(self) -> list[tuple[int, str, str]]:
        """Drop every obligation whose checkout is gone, returning ``(pk, branch, repo_path)`` each.

        Not a relaxation of the no-orphan invariant: a deleted checkout cannot be
        pushed from, so ``ensure-pr`` can never discharge the row and ``t3 doctor
        check`` would report it for good. Nothing work-bearing goes with it — a branch
        that WAS pushed stays covered by the orphan-branch guard on the remote, and one
        that was not is already gone with the directory, row or no row.
        """
        gone = [row for row in self.all() if not Path(row.repo_path).exists()]
        self.filter(pk__in=[row.pk for row in gone]).delete()
        return [(row.pk, row.branch, row.repo_path) for row in gone]

    def overdue(self) -> models.QuerySet["PendingPullRequest"]:
        return self.filter(drain_attempts__gte=MAX_DRAIN_ATTEMPTS)


class PendingPullRequest(models.Model):
    repo_path = models.CharField(max_length=1024)
    branch = models.CharField(max_length=255)
    reason = models.CharField(max_length=255, blank=True, default="")
    spec = models.JSONField(default=dict, blank=True)
    review_destination = models.URLField(max_length=1024, blank=True, default="")
    review_sha = models.CharField(max_length=40, blank=True, default="")
    deferred_at = models.DateTimeField(default=timezone.now)
    drain_attempts = models.PositiveIntegerField(default=0)
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    last_error = models.TextField(blank=True, default="")

    objects: ClassVar[PendingPullRequestManager] = PendingPullRequestManager()

    class Meta:
        db_table = "teatree_pending_pull_request"
        ordering: ClassVar = ["-deferred_at"]
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["repo_path", "branch"], name="uniq_pending_pr_repo_branch"),
        ]

    def __str__(self) -> str:
        return f"pending-pr<{self.pk}:{self.branch}@{self.repo_path}>"

    @property
    def intended_title(self) -> str:
        title = self.spec.get("title") if isinstance(self.spec, dict) else None
        return str(title or "")

    def record_failed_drain(self, *, error: str = "") -> None:
        """Count one drain that could not discharge the obligation.

        An ``F`` increment rather than a read-modify-write: the drain and a
        concurrent pre-push re-deferral both touch this row, and a lost update
        here would hold the obligation permanently below the doctor threshold.
        """
        type(self).objects.filter(pk=self.pk).update(
            drain_attempts=models.F("drain_attempts") + 1,
            last_attempt_at=timezone.now(),
            last_error=error,
        )
        self.refresh_from_db(fields=["drain_attempts", "last_attempt_at", "last_error"])


#: Failed attempts (a composing Task that failed, returned no question, or whose text the card checks
#: rejected) a request may accumulate before the doctor calls it stuck — mirrors
#: ``PendingPullRequest.MAX_DRAIN_ATTEMPTS``'s shape. Reaching it never stops the retries.
#: An unaudited-merge alert that reaches it goes out in the factory's fixed wording, with no further model turn.
MAX_ESCALATION_ATTEMPTS = 3

#: How long a request waits after a failed attempt before another composing Task is dispatched, so a
#: composer that keeps failing costs one Task an hour, not one a tick.
RETRY_AFTER = timedelta(hours=1)

FAILED_TASK_ERROR = "the composing task failed"

#: The one obligation that needs no composing Task: an alert the owner must read, worded by the model in the loop.
UNAUDITED_MERGE_KIND = "unaudited-merge"

#: How long a composing Task may sit un-admitted/un-claimed before the doctor calls
#: THAT stuck too — ``attempts`` alone never moves while a Task the admission lane
#: never seats stays un-run forever.
STUCK_TASK_AGE = timedelta(hours=1)


class EscalationRequestManager(models.Manager["EscalationRequest"]):
    def overdue(self) -> models.QuerySet["EscalationRequest"]:
        stuck_cutoff = timezone.now() - STUCK_TASK_AGE
        return (
            self.filter(status=EscalationRequest.Status.PENDING)
            .exclude(situation_kind=UNAUDITED_MERGE_KIND)
            .filter(
                models.Q(attempts__gte=MAX_ESCALATION_ATTEMPTS)
                | models.Q(task__created_at__lte=stuck_cutoff, task__status__in=Task.Status.active())
            )
        )

    def unsent_alerts(self) -> models.QuerySet["EscalationRequest"]:
        """Alerts still owed to the owner, oldest first: recorded when first seen, kept until sent or settled."""
        return self.filter(situation_kind=UNAUDITED_MERGE_KIND, status=EscalationRequest.Status.PENDING).order_by("pk")

    def unworded_alerts(self) -> models.QuerySet["EscalationRequest"]:
        """Alerts whose wording or sending has failed at least once: what the doctor and the statusline name."""
        return self.unsent_alerts().filter(attempts__gte=1)


class EscalationRequest(models.Model):
    if TYPE_CHECKING:
        task_id: int | None

    class Status(models.TextChoices):
        PENDING = "pending", "Pending"
        RECORDED = "recorded", "Recorded"
        RESOLVED = "resolved", "Resolved"

    situation_kind = models.CharField(max_length=32)
    dedupe_marker = models.CharField(max_length=64, db_index=True)
    facts = models.JSONField(default=dict)
    decision = models.CharField(max_length=32)
    private_context = models.JSONField(default=dict, blank=True)
    ticket = models.ForeignKey(
        "core.Ticket", on_delete=models.CASCADE, null=True, blank=True, related_name="escalation_requests"
    )
    task = models.ForeignKey("core.Task", on_delete=models.SET_NULL, null=True, blank=True, related_name="+")
    status = models.CharField(max_length=16, choices=Status.choices, default=Status.PENDING)
    attempts = models.PositiveIntegerField(default=0)
    last_error = models.TextField(blank=True, default="")
    last_attempt_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    resolved_at = models.DateTimeField(null=True, blank=True)

    objects: ClassVar[EscalationRequestManager] = EscalationRequestManager()

    class Meta:
        db_table = "teatree_escalation_request"
        ordering: ClassVar = ["-created_at"]

    def __str__(self) -> str:
        return f"escalation-request<{self.pk}:{self.situation_kind} '{self.dedupe_marker}'>"

    def record_rejected_composition(self, *, error: str) -> None:
        """One dispatched composer produced no usable card — count it, leave the obligation owed."""
        type(self).objects.filter(pk=self.pk).update(
            attempts=models.F("attempts") + 1, last_error=error, last_attempt_at=timezone.now()
        )
        self.refresh_from_db(fields=["attempts", "last_error", "last_attempt_at"])

    def count_failed_task(self) -> bool:
        """Count a FAILED composing Task as one attempt, once, and detach it.

        Detaching the Task is what makes the count idempotent: the next call finds no failed Task to count.
        """
        task = self.task
        if task is None or task.status != Task.Status.FAILED:
            return False
        last = task.attempts.effective().order_by("-pk").first()
        detail = f": {last.error[:200]}" if last is not None and last.error else ""
        counted = (
            type(self)
            .objects.filter(pk=self.pk, task_id=task.pk)
            .update(
                attempts=models.F("attempts") + 1,
                last_error=f"{FAILED_TASK_ERROR}{detail}",
                last_attempt_at=timezone.now(),
                task=None,
            )
        )
        if counted:
            self.refresh_from_db(fields=["attempts", "last_error", "last_attempt_at", "task"])
        return bool(counted)

    def mark_resolved(self, reason: str) -> bool:
        """Close a request the world settled before it was needed (e.g. the merge got its audit)."""
        updated = bool(
            type(self)
            .objects.filter(pk=self.pk, status=self.Status.PENDING)
            .update(status=self.Status.RESOLVED, resolved_at=timezone.now(), last_error=reason)
        )
        if updated:
            self.status = self.Status.RESOLVED
        return updated

    def retry_is_due(self) -> bool:
        """Whether the last failed attempt is old enough for another composing Task."""
        return self.last_attempt_at is None or timezone.now() - self.last_attempt_at >= RETRY_AFTER

    def mark_recorded(self) -> bool:
        """Stamp this request settled once its composed card became a real ``DeferredQuestion`` row.

        A single-use CAS on ``status`` so a retried completion handler (a re-tick
        racing the same Task) never double-stamps :attr:`resolved_at`.
        """
        updated = bool(
            type(self)
            .objects.filter(pk=self.pk, status=self.Status.PENDING)
            .update(status=self.Status.RECORDED, resolved_at=timezone.now())
        )
        if updated:
            self.status = self.Status.RECORDED
        return updated
