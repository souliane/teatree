"""Verify landed coding work against the branch heads the dispatch inherited."""

from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.core.modelkit.git_observations import checkout_reads
from teatree.core.modelkit.phases import normalize_phase
from teatree.core.modelkit.task_failure_taxonomy import RESULT_ERROR_MARKER, TEST_LOGIN_REFUSED_MARKER
from teatree.core.models.already_fixed import already_fixed_accepted
from teatree.core.models.e2e_landing_refusals import login_refused_at, stack_refused_head
from teatree.core.models.e2e_mandatory_run import E2eMandatoryRun
from teatree.core.models.e2e_task_target import E2eTaskTarget
from teatree.core.models.fix_record_types import already_fixed_claim
from teatree.core.models.task_checkout import task_checkout_path, task_checkout_rows
from teatree.core.models.task_claim import claim_generation
from teatree.core.models.ticket import Ticket
from teatree.core.models.ticket_worktree_checks import (
    WorktreeProbeUnverifiableError,
    worktree_has_commits_ahead,
    worktree_tracked_dirty_path,
)
from teatree.core.models.worktree import Worktree
from teatree.utils import git
from teatree.utils.git_default_branch import origin_default_branch_or_local_main
from teatree.utils.run import CommandFailedError, TimeoutExpired

if TYPE_CHECKING:
    from teatree.core.models.e2e_checkout_inputs import E2eCheckoutInputs
    from teatree.core.models.e2e_mandatory_run import E2eMandatoryRunQuerySet
    from teatree.core.models.task import Task

LANDING_PHASES = frozenset({"coding", "debugging"})

_UNVERIFIED_PREFIX = "landing_unverified:"
#: The one landing refusal a worker commit of the run's staged change can answer.
UNCOMMITTED_CHANGES_ERROR = f"{_UNVERIFIED_PREFIX} uncommitted tracked changes"
#: Fixed text, never the agent's words: the failure kind is read from it by containment.
E2E_SPEC_UNEXECUTED_ERROR = (
    f"{RESULT_ERROR_MARKER} the e2e run executed no spec: no spec result is recorded for the ticket's head since "
    "this attempt started, so the run never reached its assertions"
)
E2E_STACK_DOWN_ERROR = (
    f"{RESULT_ERROR_MARKER} the e2e stack did not come up, so no spec ran; its cause is recorded on the ticket at "
)
E2E_TEST_LOGIN_REFUSED_ERROR = (
    f"{TEST_LOGIN_REFUSED_MARKER} test login refused: the test site refused the test login, so no spec ran; "
    "the login is not tried again from here"
)


def _dispatch_key(task: "Task") -> str:
    return f"{task.pk}:{claim_generation(task)}"


def record_landing_start(task: "Task", *, phase: str) -> None:
    if normalize_phase(phase or task.phase) not in LANDING_PHASES:
        return
    heads = {str(wt.pk): _branch_head(wt) for wt in task_checkout_rows(task) if _on_disk_repo(wt) and wt.branch}
    task.ticket.merge_extra(merge_into_dicts={"landing_dispatch_heads": {_dispatch_key(task): heads}})


def _branch_head(worktree: Worktree) -> str:
    try:
        return git.run(repo=worktree.checkout_path, args=["rev-parse", "--verify", f"refs/heads/{worktree.branch}"])
    except (OSError, TimeoutExpired):
        return ""


@dataclass(frozen=True, slots=True)
class LandingCheckouts:
    worktrees: list[Worktree]
    dispatch_heads: dict[str, str] | None

    @classmethod
    def for_task(cls, task: "Task") -> "LandingCheckouts":
        heads = Ticket.objects.values_list("extra__landing_dispatch_heads", flat=True).get(pk=task.ticket_id)
        dispatch = heads.get(_dispatch_key(task)) if isinstance(heads, dict) else None
        rows = Worktree.objects.for_ticket(task.ticket) if dispatch is None else task_checkout_rows(task)
        return cls([wt for wt in rows if _on_disk_repo(wt)], dispatch)

    def bases(self) -> Iterator[tuple[Worktree, str | None]]:
        return ((wt, self._committed_since(wt)) for wt in self.worktrees)

    def proved_no_commit(self) -> bool:
        return all(base is not None and not base for _, base in self.bases())

    def _committed_since(self, worktree: Worktree) -> str | None:
        """Return the diff base, empty for an unchanged branch or None for an unreadable comparison."""
        try:
            if not worktree_has_commits_ahead(worktree):
                return ""
            if self.dispatch_heads is None:
                return origin_default_branch_or_local_main(worktree.checkout_path)
            if start := self.dispatch_heads.get(str(worktree.pk)):
                new_commits = git.rev_count(repo=worktree.checkout_path, range_spec=f"{start}..{worktree.branch}")
                return start if new_commits else ""
        except (WorktreeProbeUnverifiableError, CommandFailedError, TimeoutExpired, OSError, ValueError):
            return None
        return None


def landing_verification_error(
    task: "Task", *, phase: str = "", result: Mapping[str, object] | None = None, routed: bool = False
) -> str:
    if normalize_phase(phase or task.phase) not in LANDING_PHASES:
        return ""
    checkouts = LandingCheckouts.for_task(task)
    result = result or {}
    already_fixed = already_fixed_accepted(result, checkouts.worktrees)
    if _claim_stands_in_for_files(result) and not already_fixed:
        return f"{_UNVERIFIED_PREFIX} already_fixed names no HEAD that a ticket worktree is checked out at"
    if (
        routed
        and result.get("needs_user_input")
        and not result.get("files_modified")
        and not already_fixed
        and checkouts.proved_no_commit()
    ):
        return f"{_UNVERIFIED_PREFIX} blocked before edits - needs_user_input with no files and no new commit"
    for wt in checkouts.worktrees:
        dirty_path = worktree_tracked_dirty_path(wt)
        if dirty_path is not None:
            return f"{UNCOMMITTED_CHANGES_ERROR} in {dirty_path} — files_modified never committed"
    if not checkouts.worktrees or already_fixed or not checkouts.proved_no_commit():
        return ""
    branch = checkouts.worktrees[0].branch or "(detached)"
    since = "past the base" if checkouts.dispatch_heads is None else "since dispatch"
    return f"{_UNVERIFIED_PREFIX} no new commit on {branch} — HEAD has not advanced {since}"


def _claim_stands_in_for_files(result: Mapping[str, object]) -> bool:
    return all(already_fixed_claim(result.get("fix_record"))) and not result.get("files_modified")


def _attempt_run_scopes(
    runs: "E2eMandatoryRunQuerySet",
    ticket: Ticket,
    heads: tuple[str, ...],
    observed: "E2eCheckoutInputs | None",
    *,
    legacy_head_only: bool,
) -> list[tuple[tuple[str, ...], "E2eMandatoryRunQuerySet"]]:
    scoped = []
    for inputs in observed.checkouts if observed else ():
        if inputs.head_sha not in heads:
            continue
        scope = (inputs.head_sha,)
        matching = runs.at_checkout(ticket, scope, repo_slug=inputs.repo_slug, host=inputs.repo_host)
        if legacy_head_only:
            # A head-only task still resolves to one checkout before reading its own
            # unlinked results.
            matching |= runs.at_checkout(ticket, scope).filter(repository="", lane="", posted_url="")
        scoped.append((inputs.required_specs, matching))
    return scoped


def e2e_spec_unexecuted_error(task: "Task", *, phase: str = "") -> str:
    """A ``result_error:`` refusal for an e2e run with no spec result at the ticket's head in this attempt, else ``""``.

    Red or green runs since the claim must name the specs of the task's checkout head. A bypass or a confident
    visibility assessment can exempt that head where it applies. A refused test login ends the attempt as an
    environment failure. Past a code change on the published head, the published specs still count with the new ones.
    """
    if normalize_phase(phase or task.phase) != "e2e":
        return ""
    # The run's own CLI process records the run, the assessment or the refused login after this worker loaded it.
    ticket = Ticket.objects.get(pk=task.ticket_id)
    target = E2eTaskTarget.read(phase or task.phase, task.execution_reason)
    with checkout_reads(strict=True):
        heads, observed = ticket.e2e_attempt_inputs(target)
    runs = E2eMandatoryRun.objects.all()
    if started := task.claimed_at or task.created_at:
        runs = runs.filter(recorded_at__gte=started)
    bound_to_request = bool(target and target.request_id)
    scoped = _attempt_run_scopes(
        runs, ticket, heads, observed, legacy_head_only=target is not None and not bound_to_request
    )
    if scoped or bound_to_request:
        current = runs.none()
        for _, scoped_runs in scoped:
            current |= scoped_runs
    else:
        current = runs.at_checkout(ticket, heads)
    local_specs = observed.required_specs if observed else ()
    published_specs = (
        target.specs_at(task_checkout_path(task), heads[0], local_specs) if target and len(heads) == 1 else None
    )
    if published_specs is not None:
        specs = published_specs
        covered = current.covers(specs)
    else:
        specs = local_specs
        requirements = tuple((required, scoped_runs) for required, scoped_runs in scoped if required)
        covered = (
            all(scoped_runs.covers(required) for required, scoped_runs in requirements)
            if requirements
            else current.covers()
        )
    if covered or (
        ticket.e2e_exemption()
        if target is None
        else ticket.e2e_exemption(
            heads=heads, observed=observed, waiver_only=bool(published_specs), request_id=target.request_id
        )
    ):
        return ""
    if current.exists():
        return f"{RESULT_ERROR_MARKER} the e2e run recorded no run of each changed e2e spec: {', '.join(specs)}"
    request_id = target.request_id if target else 0
    if login_refused_at(ticket, heads, request_id=request_id):
        return E2E_TEST_LOGIN_REFUSED_ERROR
    if head := stack_refused_head(ticket, heads, started, request_id=request_id):
        return E2E_STACK_DOWN_ERROR + head[:8]
    return E2E_SPEC_UNEXECUTED_ERROR


def _on_disk_repo(worktree: "Worktree") -> bool:
    """Whether *worktree* has a materialised on-disk path a git check can read."""
    path = worktree.checkout_path
    return bool(path) and Path(path).is_dir()
