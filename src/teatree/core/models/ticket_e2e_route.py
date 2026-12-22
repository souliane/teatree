"""Routes an author ticket through an e2e run and its review between testing and self-review.

The ticket stays at TESTED while both run: finishing testing mints an ``e2e`` task instead of the
self-review when the ticket's change is visible in the application and its evidence has an open merge
request to be posted on, and the self-review follows a passed e2e review. A ticket with no open merge
request goes to its self-review and its shipping step first; the e2e follows the opened merge request, and that
self-review grades a row only the open merge request can prove ``deferred``
(``rubric_grading_rules.DEFERRED_ROW_RULE``).
Nothing here adds a state; what the run found is read from ``E2eMandatoryRun``.
"""

import logging
from collections.abc import Callable, Generator
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from dataclasses import dataclass
from enum import Enum
from functools import partial
from typing import TYPE_CHECKING, cast

from django.apps import apps
from django.db.models import Q
from django_fsm import transition

from teatree.core.modelkit.gate_registry import get_gate, get_resolver
from teatree.core.modelkit.git_observations import checkout_reads, lenient_checkout_reads
from teatree.core.modelkit.phases import normalize_phase, phase_spellings
from teatree.core.models.e2e_blocked_outside import blocked_reason_at
from teatree.core.models.e2e_checkout_inputs import (
    E2eCheckoutInputs,
    OwedE2e,
    checkout_for_published_diff,
    inputs_for_attempt,
    inputs_for_checkout,
    inputs_for_published_diff,
    read_published_e2e_diff,
)
from teatree.core.models.e2e_runnable import runnable_repair_reason
from teatree.core.models.e2e_task_target import REPAIR_PREFIX, E2eTaskTarget
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.newest_task import newest_of
from teatree.core.models.ticket_checkouts import (
    checkout_heads,
    missing_coding_checkout,
    open_merge_requests,
    preview_checkouts,
    ticket_worktrees,
)
from teatree.core.models.ticket_data import TicketFacet
from teatree.core.models.ticket_e2e_heads import (
    bypass_at,
    e2e_bypass_heads,
    e2e_bypass_recorded,
    e2e_heads,
    in_scope_worktrees,
    repo_outside_e2e,
    scoped_review,
)
from teatree.core.models.ticket_retest import head_moved_since_testing
from teatree.core.models.ticket_scheduling import checkout_has_unpushed_commits
from teatree.core.models.ticket_worktree_checks import (
    WorktreeProbeUnverifiableError,
    collect_dirty_worktree_paths,
    delivery_head_sha,
    mr_worktree,
)
from teatree.utils.git_replay import read_ahead
from teatree.utils.gitlab_project_path import declared_project_path
from teatree.utils.url_slug import pr_ref_from_url

if TYPE_CHECKING:
    from teatree.core.models.e2e_gate_inputs import GateInputs
    from teatree.core.models.e2e_mandatory_run import E2eMandatoryRun
    from teatree.core.models.pull_request import PullRequest
    from teatree.core.models.task import Task
    from teatree.core.models.ticket import Ticket
    from teatree.core.models.worktree import Worktree

logger = logging.getLogger(__name__)

_RETEST_REASON = "Auto-scheduled testing — the checkout head moved after the last testing, run + QA the new head"


class E2eOutcome(Enum):
    PUBLISHED_GREEN = "published green"
    RED = "red"
    NO_RUN = "no run"


@dataclass(frozen=True, slots=True)
class E2eFinding:
    outcome: E2eOutcome
    refusal: str = ""


class TicketE2eRouteModel(TicketFacet):
    class Meta:
        abstract = True

    def e2e_specs_to_run(self: "Ticket") -> tuple[str, ...]:
        """The e2e specs the checkouts' diff changed: a green run must name each one."""
        inputs = self.e2e_gate_inputs()
        return () if inputs is None else inputs.required_specs

    def e2e_gate_inputs(self: "Ticket", *, repo: str = "") -> E2eCheckoutInputs | None:
        """The mandatory-E2E gate's inputs over the checkouts, or only *repo*'s, or ``None`` when none is read."""
        observed = _checkout_gate_inputs(self, open_scope=True, repo=repo)
        return E2eCheckoutInputs(observed) if observed else None

    def e2e_attempt_inputs(
        self: "Ticket", target: E2eTaskTarget | None
    ) -> tuple[tuple[str, ...], E2eCheckoutInputs | None]:
        if target is None:
            return checkout_heads(self), self.e2e_gate_inputs()
        return inputs_for_attempt(self, target)

    def e2e_exemption(
        self: "Ticket",
        *,
        used_counts: bool = True,
        heads: tuple[str, ...] | None = None,
        observed: E2eCheckoutInputs | None = None,
        waiver_only: bool = False,
        request_id: int = 0,
    ) -> str:
        """Why the change needs no e2e run: a person's bypass, or a confident 'not visible' assessment of its head.

        A bypass the ship gate used up still counts for what follows the opened merge request; testing and the
        finished e2e task, which lead to that gate, pass *used_counts* false.
        """
        bypassed = (
            e2e_bypass_recorded(self, used_counts=used_counts)
            if heads is None
            else bool(heads) and all(bypass_at(self, head, used_counts=used_counts) for head in heads)
        )
        if bypassed:
            return "a person's e2e bypass is recorded at the ticket's head"
        if waiver_only:
            return ""
        inputs = self.e2e_gate_inputs() if heads is None else observed
        if blocked := self.e2e_blocked_outside(heads=heads, observed=inputs, request_id=request_id):
            return blocked
        reason = inputs.assessed_reason if inputs is not None else ""
        return f"a confident assessment of the head finds the change not visible: {reason}" if reason else ""

    def e2e_blocked_outside(
        self: "Ticket",
        *,
        heads: tuple[str, ...] | None = None,
        observed: E2eCheckoutInputs | None = None,
        request_id: int = 0,
    ) -> str:
        """Why the e2e could not run, when every e2e head has its own noted block outside the factory and no run.

        Never for runtime frontend code or a changed e2e spec: there only a person's waiver stands in for the run.
        """
        ticket_wide = heads is None
        if ticket_wide and not checkout_heads(self):
            return ""
        heads = e2e_heads(self) if heads is None else heads
        if not heads:
            return ""
        inputs_at_heads = (
            _checkout_gate_inputs(self, at_merge=True) if ticket_wide else (observed.checkouts if observed else ())
        )
        return blocked_reason_at(self, heads, inputs_at_heads, request_id=request_id)

    def schedule_after_testing(
        self: "Ticket", *, parent_task: "Task | None" = None, failed_counts: bool = True
    ) -> "Task | None":
        """The e2e task for a UI ticket whose merge request is open, else the self-review that precedes shipping."""
        if owed := _owed_e2e_inputs(self, used_counts=False):
            return self._schedule_owed_e2e(
                owed, parent_task=parent_task, failed_counts=failed_counts, reuse_active=failed_counts
            )
        return self.schedule_review(parent_task=parent_task)

    @transition(field="state", source="tested", target="coded", conditions=[head_moved_since_testing])
    def retest_after_new_head(self: "Ticket", *, parent_task: "Task | None" = None) -> None:
        """Return a TESTED ticket whose checkout head moved after its testing to CODED, so it is tested again."""
        self._refuse_if_worktree_dirty("coding")
        self._consume_pending_phase_tasks("coding")
        self.schedule_testing(parent_task=parent_task, reason=_RETEST_REASON)

    def schedule_e2e_after_ship(self: "Ticket", *, failed_counts: bool = True) -> "Task | None":
        """The e2e task of a UI ticket whose MR opened with no recorded run at its head, once per head.

        The sweep passes ``failed_counts=False`` to run a head again whose e2e tasks all failed; its repair budget
        bounds those re-runs, which the ship step has none of.
        """
        return self._schedule_owed_e2e(_owed_e2e_inputs(self), failed_counts=failed_counts)

    def schedule_e2e_held_at_merge(self: "Ticket", head: str, *, reason: str) -> "Task | None":
        """The run a merge held for e2e at *head* waits for: in its request's checkout, else where only one can run it.

        Unbound, the run opens in the ticket's one checkout, which is first moved to its request's head; a checkout
        holding commits no remote has, or whose remote state cannot be read, gets no run.
        """
        worktrees = ticket_worktrees(self)
        owed = _owed_e2e_inputs(self) if worktrees else ()
        if (task := self._schedule_owed_e2e(owed, failed_counts=True)) is not None:
            return task
        if any(request.repair_reason for request in owed) or (worktrees and self.e2e_task_at(head) is not None):
            return None
        if len(worktrees) > 1 or (
            worktrees and (mr_worktree(self) is None or checkout_has_unpushed_commits(self) is not False)
        ):
            return None
        return self.schedule_e2e_at_head(head, reason=reason)

    def _schedule_owed_e2e(
        self: "Ticket",
        owed: tuple[OwedE2e, ...],
        *,
        failed_counts: bool,
        parent_task: "Task | None" = None,
        reuse_active: bool = False,
    ) -> "Task | None":
        from teatree.core.models.e2e_task_reason import e2e_task_reason

        for request in owed:
            inputs, checkout = request.inputs, request.checkout
            if inputs is None or checkout is None or inputs.unread_diff:
                continue
            target = E2eTaskTarget(
                inputs.head_sha,
                request.request_id,
                int(checkout.pk),
                None if inputs.unread_requirements else inputs.required_specs,
            )
            phase = "coding" if request.repair_reason else "e2e"
            if reuse_active:
                running = self.e2e_task_at(target.head, target=target, phase=phase)
                if running is not None and running.status in self.tasks.model.Status.active():
                    return running
            if task := self._schedule_e2e_target(
                target,
                phase=phase,
                reason=request.repair_reason or e2e_task_reason(self, inputs),
                failed_counts=failed_counts,
                parent_task=parent_task,
            ):
                return task
        return None

    def schedule_e2e_at_head(
        self: "Ticket",
        head: str,
        *,
        reason: str,
        failed_counts: bool = True,
        parent_task: "Task | None" = None,
        target: E2eTaskTarget | None = None,
    ) -> "Task | None":
        return self._schedule_e2e_target(
            target or E2eTaskTarget(head),
            phase="e2e",
            reason=reason,
            failed_counts=failed_counts,
            parent_task=parent_task,
        )

    def _schedule_e2e_target(
        self: "Ticket",
        target: E2eTaskTarget,
        *,
        phase: str,
        reason: str,
        failed_counts: bool,
        parent_task: "Task | None",
    ) -> "Task | None":
        if self.e2e_task_at(target.head, failed_counts=failed_counts, target=target, phase=phase) is not None:
            return None
        try:
            task = self.schedule_implementing(phase, reason=f"{reason} {target.marker}", parent_task=parent_task)
            return task if normalize_phase(task.phase) == "planning" or target.marker in task.execution_reason else None
        except InvalidTransitionError as exc:
            logger.warning("Ticket %s opened its MR but its e2e task was not queued: %s", self.pk, exc)
            return None

    def e2e_task_at(
        self: "Ticket",
        head: str,
        *,
        failed_counts: bool = True,
        target: E2eTaskTarget | None = None,
        phase: str | None = None,
    ) -> "Task | None":
        """The newest browser or repair task at *head*, optionally restricted to its phase or request."""
        tasks = self.tasks.filter(
            Q(phase__in=phase_spellings("e2e"))
            | Q(phase__in=phase_spellings("coding"), execution_reason__startswith=REPAIR_PREFIX),
            execution_reason__contains=f"(head {head[:12]}",
        )
        if phase is not None:
            tasks = tasks.filter(phase__in=phase_spellings(phase))
        if target is not None:
            tasks = tasks.exclude(
                pk__in=[
                    task.pk
                    for task in tasks
                    if not target.matches(E2eTaskTarget.read(task.phase, task.execution_reason))
                ]
            )
        if not failed_counts:
            tasks = tasks.exclude(status=self.tasks.model.Status.FAILED)
        return newest_of(tasks)

    def owed_e2e_head(self: "Ticket") -> str:
        """The e2e head this author ticket's visible change still owes a run at, '' when none is owed or read."""
        return next((request.inputs.head_sha for request in _owed_e2e_inputs(self) if request.inputs), "")

    def read_git_before_shipping(self: "Ticket") -> AbstractContextManager[None]:
        """Read the git ``ship()`` reads now, for a write window that opens inside this block."""
        return _read_ahead(partial(_ship_reads, self))

    def read_git_before_completing(self: "Ticket", phase: str, *, strict: bool = False) -> AbstractContextManager[None]:
        """Read the git that a completed *phase* task's transition, or its follow-up, reads now, before its window."""
        return _completion_reads(self, phase, strict=strict)

    def read_git_before_scheduling(self: "Ticket") -> AbstractContextManager[None]:
        """Read the git that scheduling this author ticket's next phase reads now, before its write window opens."""
        if self.role != self.Role.AUTHOR:
            return nullcontext()
        return _read_ahead(partial(_scheduling_reads, self))

    def read_git_before_requesting_review(self: "Ticket") -> AbstractContextManager[None]:
        """Read the git the review-request gates read now, for a write window that opens inside this block."""
        return _read_ahead(self.review_is_requestable)

    def schedule_e2e_review(self: "Ticket", *, parent_task: "Task") -> "Task":
        return self._schedule_phase_task(
            "e2e_reviewing", "Auto-scheduled e2e review — judge the plan and the evidence", parent_task
        )

    def schedule_e2e_repair(self: "Ticket", *, reason: str, parent_task: "Task") -> "Task":
        return self._schedule_phase_task("e2e", reason, parent_task)


@contextmanager
def _completion_reads(ticket: "Ticket", phase: str, *, strict: bool) -> Generator[None]:
    normalized = normalize_phase(phase)
    reads = _TRANSITION_READS.get(normalized)
    if normalized == "coding" and ticket.pk:
        ticket = type(ticket).objects.get(pk=ticket.pk)
    acts = reads is not None and get_resolver("completion_acts_in")(normalized, ticket.state)
    acts = acts or (normalized == "coding" and missing_coding_checkout(ticket))
    ahead = _read_ahead(partial(reads, ticket), refresh=normalized == "coding") if reads and acts else nullcontext()
    with checkout_reads(strict=strict), ahead:
        yield


def _read_ahead(warm: Callable[[], object], *, refresh: bool = False) -> AbstractContextManager[None]:
    """Read *warm*'s git now; only a strict read that needs an unread checkout refuses it, never the warm-up."""
    return read_ahead(partial(_leniently, warm), refresh=refresh)


def _leniently(warm: Callable[[], object]) -> None:
    with lenient_checkout_reads():
        warm()


def _ship_reads(ticket: "Ticket") -> None:
    collect_dirty_worktree_paths(ticket)
    checkout_heads(ticket)
    _owed_e2e_inputs(ticket)


def _shipping_completion_reads(ticket: "Ticket") -> None:
    """What a shipping completion reads: the ship gate's git and the self-review carry it checks before it ships."""
    _ship_reads(ticket)
    get_resolver("shipping_self_review_reads")(ticket)


def _testing_reads(ticket: "Ticket") -> None:
    collect_dirty_worktree_paths(ticket)
    checkout_heads(ticket)
    delivery_head_sha(ticket)
    change_needs_e2e(ticket)
    _owed_e2e_inputs(ticket, used_counts=False)


def _scheduling_reads(ticket: "Ticket") -> None:
    _SCHEDULING_READS.get(ticket.state, _ship_reads)(ticket)
    checkout_heads(ticket)  # every task mint keys its input on the checkout heads


def _coding_reads(ticket: "Ticket") -> None:
    get_gate("plan_currency_reads")(ticket)


def _retest_reads(ticket: "Ticket") -> None:
    _testing_reads(ticket)
    checkout_has_unpushed_commits(ticket)


def _planning_completion_reads(ticket: "Ticket") -> None:
    _coding_reads(ticket)
    checkout_heads(ticket)


def _coding_completion_reads(ticket: "Ticket") -> None:
    """What a coding completion reads: the plan check where code fires, a held review's fix rounds, and the mint."""
    rows = cast("list[Worktree]", get_resolver("adopt_named_checkouts")(ticket, preview=True))
    with preview_checkouts(ticket, rows):
        if ticket.state in ticket.transition_sources("code"):
            _coding_reads(ticket)
        collect_dirty_worktree_paths(ticket)
        head_moved_since_testing(ticket)
        checkout_has_unpushed_commits(ticket)
        get_resolver("fix_round_reads")(ticket)
        checkout_heads(ticket)


def _e2e_completion_reads(ticket: "Ticket") -> None:
    """What an e2e completion reads: the run's finding, the exemption's heads and gate inputs, and the next mint."""
    e2e_finding(ticket)
    e2e_bypass_heads(ticket)
    ticket.e2e_blocked_outside()
    ticket.e2e_gate_inputs()
    checkout_heads(ticket)


def _e2e_review_completion_reads(ticket: "Ticket") -> None:
    e2e_heads(ticket)
    checkout_heads(ticket)


def _reviewing_completion_reads(ticket: "Ticket") -> None:
    """What a reviewing completion reads: the review transition's checks and the shipping mint."""
    collect_dirty_worktree_paths(ticket)
    with suppress(WorktreeProbeUnverifiableError):  # the transition itself refuses an unreadable checkout
        ticket.has_shippable_diff()
    get_resolver("shipping_self_review_reads")(ticket)
    get_resolver("pull_request_owing_review")(ticket)
    checkout_heads(ticket)


#: What scheduling a ticket's next phase reads in each state; any other state reads what shipping reads.
_SCHEDULING_READS: dict[str, Callable[["Ticket"], None]] = {
    "plan_recorded": _coding_reads,
    "coded": _retest_reads,
    "tested": _retest_reads,
}
#: What completing a task of each phase reads in the states it acts in; scoping's walk reads no git.
_TRANSITION_READS: dict[str, Callable[["Ticket"], None]] = {
    "planning": _planning_completion_reads,
    "coding": _coding_completion_reads,
    "testing": _testing_reads,
    "e2e": _e2e_completion_reads,
    "e2e_reviewing": _e2e_review_completion_reads,
    "reviewing": _reviewing_completion_reads,
    "shipping": _shipping_completion_reads,
}


def diff_display_impacting(ticket: "Ticket") -> bool | None:
    """The mandatory-E2E gate's own verdict on the ticket's checkouts, or ``None`` when it has nothing to read.

    ``None`` means the overlay declares no mandatory-E2E repo scope or the ticket records no checkout of a repository
    the merge judges e2e on. A recorded checkout whose diff cannot be read is presumed visible. The decision reads
    local git only, because it runs inside the completion lock.
    """
    inputs = _checkout_gate_inputs(ticket)
    return any(checkout.display_impacting for checkout in inputs) if inputs else None


def _checkout_gate_inputs(
    ticket: "Ticket", *, at_merge: bool = False, open_scope: bool = False, repo: str = ""
) -> "tuple[GateInputs, ...]":
    worktrees = ticket_worktrees(ticket)
    if not worktrees:
        return ()
    review = scoped_review(ticket, at_merge=at_merge or open_scope)
    if review is None:
        return ()
    return tuple(
        inputs_for_checkout(ticket, worktree.checkout_path, slug)
        for worktree, slug in in_scope_worktrees(ticket, review, at_merge=at_merge, worktrees=worktrees)
        if not repo or declared_project_path(slug) == declared_project_path(repo)
    )


def change_needs_e2e(ticket: "Ticket") -> bool:
    """Whether the merge gate requires evidence for the change in the ticket's scoped checkouts."""
    inputs = ticket.e2e_gate_inputs()
    return inputs is not None and inputs.requires_evidence


def _owed_e2e_inputs(ticket: "Ticket", *, used_counts: bool = True) -> tuple[OwedE2e, ...]:
    requests = open_merge_requests(ticket).order_by("pk") if ticket.role == ticket.Role.AUTHOR else ()
    if not requests or (review := scoped_review(ticket, at_merge=True)) is None:
        return ()
    worktrees = in_scope_worktrees(ticket, review, at_merge=True)
    pending: list[OwedE2e] = []
    for request in requests:
        slug = ref.slug if (ref := pr_ref_from_url(request.url)) else request.repo
        if not repo_outside_e2e(review, ticket, slug):
            owed = _request_owing_e2e(ticket, request, worktrees, used_counts=used_counts)
            if owed is not None:
                pending.append(owed)
    return tuple(pending)


def _request_owing_e2e(
    ticket: "Ticket",
    request: "PullRequest",
    worktrees: "list[tuple[Worktree, str]]",
    *,
    used_counts: bool,
) -> OwedE2e | None:
    read = read_published_e2e_diff(request.url)
    if read.failed:
        return OwedE2e(int(request.pk))
    published = read.value
    if published is None or bypass_at(ticket, published.head, used_counts=used_counts):
        return None
    inputs = inputs_for_published_diff(ticket, request, published)
    if not inputs.requires_evidence or e2e_finding(ticket, checkout=inputs).outcome is not E2eOutcome.NO_RUN:
        return None
    if ticket.e2e_blocked_outside(
        heads=(published.head,), observed=E2eCheckoutInputs((inputs,)), request_id=request.pk
    ):
        return None
    checkout = checkout_for_published_diff(worktrees, request, published)
    repair = ""
    if checkout is not None and not inputs.unread_requirements:
        target = E2eTaskTarget(published.head, int(request.pk), int(checkout.pk), inputs.required_specs)
        repair = runnable_repair_reason(ticket, checkout.checkout_path, target, inputs.required_legs)
    return OwedE2e(int(request.pk), inputs, checkout, repair)


def e2e_finding(ticket: "Ticket", *, checkout: "GateInputs | None" = None) -> E2eFinding:
    """What the ticket's e2e runs recorded: a red run at any checkout head outweighs a green one at an e2e head."""
    runs_model = cast("type[E2eMandatoryRun]", apps.get_model("core", "E2eMandatoryRun"))
    checked = checkout_heads(ticket) if checkout is None else (checkout.head_sha,)
    repo = checkout.repo_slug if checkout is not None else ""
    host = checkout.repo_host if checkout is not None else ""
    observed = _checkout_gate_inputs(ticket, at_merge=True) if checkout is None else (checkout,)
    failures = (
        runs_model.objects.at_checkout(
            ticket, (inputs.head_sha,), repo_slug=inputs.repo_slug, host=inputs.repo_host
        ).first_failure(inputs.required_legs if checkout is not None else ())
        for inputs in observed
    )
    red = next((failure for failure in failures if failure is not None), None)
    if red is None and checkout is None:
        at_any_head = runs_model.objects.at_checkout(ticket, checked)
        red = (at_any_head.filter(repository="", posted_url="") if observed else at_any_head).first_failure(())
    if red is not None:
        return E2eFinding(
            E2eOutcome.RED, f"the e2e spec {red.spec} ran red at {red.head_sha[:12]}. {_trace_of(ticket, red)}"
        )
    required = [inputs for inputs in observed if inputs.requires_evidence]
    for inputs in required:
        if unavailable := inputs.unread_diff or inputs.unread_requirements:
            return E2eFinding(E2eOutcome.NO_RUN, unavailable)
        if inputs.lacks_a_spec:
            return E2eFinding(E2eOutcome.NO_RUN, "the runtime frontend change adds or edits no e2e spec that proves it")
    heads = tuple(inputs.head_sha for inputs in required) or (e2e_heads(ticket) if checkout is None else checked)
    missing_at = [
        inputs
        for inputs in required
        if not runs_model.has_green_evidence(
            ticket, inputs.head_sha, legs=inputs.required_legs, repo_slug=inputs.repo_slug, host=inputs.repo_host
        )
    ]
    if (required and not missing_at) or (
        not required and any(runs_model.has_green_evidence(ticket, head, repo_slug=repo, host=host) for head in heads)
    ):
        return E2eFinding(E2eOutcome.PUBLISHED_GREEN)
    unserved = [leg.label for inputs in missing_at for leg in inputs.uncovered_legs()]
    missing = f"; it must serve {'; '.join(unserved)}" if unserved else ""
    return E2eFinding(
        E2eOutcome.NO_RUN,
        f"the e2e task completed but no green run whose evidence is posted on a note is recorded at "
        f"{', '.join(head[:12] for head in heads) or 'any checkout head'}{missing}",
    )


def _trace_of(ticket: "Ticket", run: "E2eMandatoryRun") -> str:
    last = (ticket.extra or {}).get("e2e_last_run")
    trace = str(last.get("trace", "")) if isinstance(last, dict) and last.get("head") == run.head_sha else ""
    return f"Trace: {trace}" if trace else "No trace was captured."
