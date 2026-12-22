"""The sweep's CI gate: forge dispatch + the verdict-based skip classifiers.

Split out of ``pr_sweep``/``pr_sweep_decision`` (module-health LOC/function-count
caps) — this is one cohesive concern: deciding the sweep's skip reason from the
CI state of the forge *pr* was read from.
"""

from collections.abc import Callable

from teatree.core.merge import CodeHostQuery
from teatree.core.modelkit.forge_readability import CHECKS_UNREADABLE
from teatree.loop.scanners.pr_sweep_decision import red_required_at_stale_base, with_ci_context
from teatree.loop.scanners.pr_sweep_types import GITLAB_PIPELINE_CHECK_NAME, MergeAttempt, PrSummary, skip_attempt
from teatree.utils.pr_ref import PrRef


def ci_block_attempt(
    pr: PrSummary, *, reason: str, failing: set[str], remedy: Callable[[PrSummary], MergeAttempt]
) -> MergeAttempt:
    """A red check on a stale base is unknown until a branch update reruns it."""
    if reason != "ci_red" or not red_required_at_stale_base(
        failing, behind_main=pr.behind_main, conflicted=pr.is_conflicted
    ):
        return with_ci_context(skip_attempt(pr, reason=reason), pr=pr, failing=failing)
    return with_ci_context(remedy(pr), pr=pr, failing=failing)


def ci_gate_verdict(pr: PrSummary) -> tuple[str | None, set[str]]:
    """Classify the CI of the forge *pr* was READ from: GitLab's head pipeline, or GitHub's required checks by name.

    Any other forge raises :class:`BackendResolutionError` from :meth:`CodeHostQuery.for_ref`: answering green or
    skipping would hide a pull request the sweep cannot judge yet.
    """
    query = CodeHostQuery.for_ref(PrRef(slug=pr.slug, pr_id=pr.number, host_kind=pr.host_kind))
    if pr.host_kind != "github":
        return classify_gitlab_sweep_ci(query.required_checks_status())
    verdict, failing = query.required_checks()
    return _classify_aggregated_verdict(verdict, red_checks=set(failing))


def classify_gitlab_sweep_ci(verdict: str) -> tuple[str | None, set[str]]:
    """The sweep's CI decision on GitLab, from the head pipeline's own verdict.

    The head pipeline's status already aggregates the required jobs server-side and
    fails closed to ``pending`` when no pipeline ran.
    """
    return _classify_aggregated_verdict(verdict, red_checks={GITLAB_PIPELINE_CHECK_NAME})


def _classify_aggregated_verdict(verdict: str, *, red_checks: set[str]) -> tuple[str | None, set[str]]:
    if verdict == "green":
        return None, set()
    if verdict == "pending":
        return "ci_pending", set()
    # A read that failed saw no red: calling it ``ci_red`` let the stale-base remedy merge-update the branch.
    if verdict == CHECKS_UNREADABLE:
        return "required_checks_indeterminate", set()
    return "ci_red", red_checks
