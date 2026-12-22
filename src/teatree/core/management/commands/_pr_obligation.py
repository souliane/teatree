"""The pull request ensure-pr owes when it defers: recorded where the drain reads it, discharged once it settles."""

import logging
from dataclasses import asdict
from pathlib import Path
from typing import TYPE_CHECKING, cast

from django.db import DatabaseError

from teatree.core.backend_protocols import PullRequestSpec
from teatree.core.management.commands._ensure_pr_result import DISPOSABLE_CHECKOUT_SKIP, REASON_MAX, EnsurePrResult
from teatree.core.models.pending_pull_request import settles_obligation
from teatree.utils.disposable_checkout import is_disposable_checkout

if TYPE_CHECKING:
    from collections.abc import Callable

    from teatree.core.models.pending_pull_request import PendingPullRequestManager, SerializedPrSpec

logger = logging.getLogger(__name__)


def _write_obligation_ledger(write: "Callable[[PendingPullRequestManager], object]", branch_name: str) -> None:
    """A busy control DB is not a reason to drop the write.

    A transient lock failure is retried and a lock that never clears SURFACES rather
    than shipping a branch with no PR and no record of one. Only a pre-migration
    missing relation degrades to a logged warning: this runs inside the pre-push
    hook, and refusing the push over an unmigrated control DB would wedge every
    commit on the machine. The schema guard in ``t3 doctor check`` surfaces that state.
    """
    from teatree.core.modelkit.db_retry import is_missing_table_error, retry_on_locked
    from teatree.core.models import PendingPullRequest

    try:
        retry_on_locked(lambda: write(PendingPullRequest.objects))
    except DatabaseError as exc:
        if not is_missing_table_error(exc):
            raise
        logger.warning("ensure-pr could not update the obligation for %s — run `t3 doctor check`", branch_name)


def owe_pr(
    repo_path: str, branch_name: str, *, reason: str, spec: PullRequestSpec | None = None, review_destination: str = ""
) -> EnsurePrResult:
    """Persist the deferred PR as a durable obligation and return the deferral result.

    The path is resolved to an ABSOLUTE one first: the hook defers with the
    default ``"."`` in the worktree's cwd, and the drain and the doctor read the
    stored value from the dispatch loop's cwd, where ``"."`` is a different
    checkout entirely.
    """
    resolved_path = str(Path(repo_path).resolve())
    if is_disposable_checkout(resolved_path):
        logger.info("ensure-pr owes nothing for %s: %s is disposable", branch_name, resolved_path)
        return EnsurePrResult(skipped=DISPOSABLE_CHECKOUT_SKIP, branch=branch_name, owed=False)
    _write_obligation_ledger(
        lambda ledger: ledger.owe(
            repo_path=resolved_path,
            branch=branch_name,
            reason=reason,
            spec=cast("SerializedPrSpec", asdict(spec)) if spec is not None else None,
            review_destination=review_destination,
        ),
        branch_name,
    )
    return EnsurePrResult(
        skipped=reason,
        branch=branch_name,
        hint=f"t3 <overlay> pr ensure-pr --repo {resolved_path} --branch {branch_name}",
        owed=True,
    )


def discharge_if_settled(repo_path: str, branch_name: str, result: EnsurePrResult) -> EnsurePrResult:
    """Retire an earlier deferral once a run settles its branch."""
    if not settles_obligation(result):
        return result
    resolved_path = str(Path(repo_path).resolve())
    try:
        _write_obligation_ledger(
            lambda ledger: ledger.discharge(repo_path=resolved_path, branch=branch_name, unbound_only=True),
            branch_name,
        )
    except DatabaseError:
        logger.warning("ensure-pr settled %s but could not retire its obligation — the drain will", branch_name)
    return result


def owe_refused_pr(repo_path: str, branch_name: str, refusal: str, *, review_destination: str = "") -> EnsurePrResult:
    """The pre-push hook lets the push through, so the refused PR stays owed, for the cause the refusal names."""
    owed = owe_pr(repo_path, branch_name, reason=refusal[:REASON_MAX], review_destination=review_destination)
    owed["error"] = refusal
    return owed
