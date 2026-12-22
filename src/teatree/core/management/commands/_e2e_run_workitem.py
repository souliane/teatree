"""The ``e2e run <work-item>`` keystone: resolve → ladder → run → record.

Split out of :mod:`.e2e` so the
work-item orchestration — resolve the Ticket, apply the environment ladder,
dispatch the runner, and record ``{sha, result, artifacts_dir}`` to the durable
recipe — lives in one module the thin ``run`` command delegates to.
"""

from collections.abc import Callable
from dataclasses import dataclass, replace

from teatree.core.intake.e2e_workitem import record_run, resolve_environment, resolve_run_provenance
from teatree.core.intake.run_worktree import worktree_of_this_run
from teatree.core.invocation_cwd import caller_cwd
from teatree.core.management.commands._e2e_run_result import BrowserRunExit
from teatree.core.management.commands._e2e_runners import allocate_artifacts_dir, e2e_artifacts_root
from teatree.core.models import Ticket, Worktree
from teatree.core.models.e2e_blocked_outside import ENVIRONMENT_CAUSE
from teatree.core.overlay_loader import get_overlay
from teatree.utils import git
from teatree.utils.env import scoped_environ
from teatree.utils.overlay_pin import overlay_pinned

#: Targets whose run does NOT happen in a local workspace, so a missing one is
#: not a readiness failure. ``stack`` reaches a remote host;
#: a worktree, when present, only supplies the SHA-set and the artifacts root.
WORKSPACE_OPTIONAL_TARGETS = frozenset({"stack"})


@dataclass(frozen=True, slots=True)
class WorkItemRunRequest:
    """Inputs that identify a work-item E2E run and its evidence target."""

    work_item: str
    at: str
    test_path: str
    target: str


def _run_in_the_runs_checkout(
    own: Worktree, request: WorkItemRunRequest, *, dispatch: Callable[[str], str], write_err: Callable[[str], None]
) -> str:
    """The suite on the checkout an agent run works in; the worker records its result, a run's pod has no database."""
    ticket = own.ticket
    if request.work_item not in {str(ticket.pk), ticket.ticket_number, ticket.issue_url}:
        write_err(f"a run tests its own ticket, {ticket.issue_url or ticket.pk}, not {request.work_item!r}")
        raise SystemExit(2)
    result = dispatch(allocate_artifacts_dir(str(e2e_artifacts_root(own.worktree_path))))
    write_err("not recorded from here: record this run with `lifecycle record-e2e-run`")
    return result


def run_work_item(
    request: WorkItemRunRequest,
    *,
    dispatch: Callable[[str], str],
    write_err: Callable[[str], None],
) -> str:
    """Resolve the work item, run its e2e via *dispatch*, and record run provenance.

    Deterministic outcome: either the e2e result, or a precise readiness failure
    naming the exact provisioning gap (which repo at which ref) — except for a
    :data:`WORKSPACE_OPTIONAL_TARGETS` target, which runs with no local
    workspace at all. *dispatch* runs
    the resolved runner (the caller binds the runner + flags); the recorded
    ``last_run`` carries the SHA-set, the run provenance, and the run's
    out-of-repo artifacts root so a later ``--from-seams`` assembly needs
    no re-derivation.
    """
    if (own := worktree_of_this_run(str(caller_cwd()))) is not None:
        return _run_in_the_runs_checkout(own, request, dispatch=dispatch, write_err=write_err)
    try:
        ticket = Ticket.objects.resolve(request.work_item)
    except Ticket.DoesNotExist:
        write_err(
            f"No work item matching {request.work_item!r} (looked up by pk and issue_url). "
            "Provision it first: t3 <overlay> workspace ticket <issue_url>",
        )
        raise SystemExit(2) from None

    resolution = resolve_environment(ticket, at=request.at)
    if resolution.rung != "existing" and request.target not in WORKSPACE_OPTIONAL_TARGETS:
        refs = ", ".join(f"{repo}@{ref}" for repo, ref in sorted(resolution.provision_at.items()))
        write_err(
            f"E2E readiness failed for {ticket}: workspace not present on disk.\n"
            f"Ladder rung '{resolution.rung}' requires provisioning: {refs or '(no repos in recipe)'}.\n"
            "Provision the work item first: t3 <overlay> workspace ticket <issue_url>",
        )
        raise SystemExit(1)

    per_repo_shas: dict[str, str] = {}
    for repo, wt_path in resolution.repo_dirs.items():
        try:
            per_repo_shas[repo] = git.head_sha(repo=wt_path)
        except Exception:  # noqa: BLE001 — an unresolvable head SHA degrades to empty, never aborts discovery
            per_repo_shas[repo] = ""

    first_repo_dir = next(iter(resolution.repo_dirs.values()), "")
    parent = str(e2e_artifacts_root(first_repo_dir)) if first_repo_dir else ""
    artifacts_dir = allocate_artifacts_dir(parent)
    overlay = get_overlay(ticket.overlay or None)
    overlay.prepare_e2e_evidence(ticket)
    provenance = replace(resolve_run_provenance(overlay, request.test_path), artifacts_dir=artifacts_dir)

    try:
        with overlay_pinned(ticket.overlay), scoped_environ({"T3_ORIG_CWD": first_repo_dir} if first_repo_dir else {}):
            result = dispatch(artifacts_dir)
    except SystemExit as exc:
        state = "red"
        if isinstance(exc, BrowserRunExit):
            if exc.state == ENVIRONMENT_CAUSE:
                raise
            state = exc.state
            provenance = replace(provenance, summary=exc.summary)
        record_run(
            ticket,
            env=request.target,
            result=state,
            per_repo_shas=per_repo_shas,
            provenance=provenance,
        )
        raise
    record_run(ticket, env=request.target, result="green", per_repo_shas=per_repo_shas, provenance=provenance)
    return result
