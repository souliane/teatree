"""The checkout's quality tools a control-plane role is asked for: a typed job in a run pod, judged from its result.

The worker never starts them itself where runs write the checkouts. It names the tool and the clean commit, a run pod
runs the image's own ``t3`` there, and only a pass of the job's run and its result, both bound to that commit, and the
checkout still at that commit afterwards, is a pass. Everything else exits non-zero.
"""

from pathlib import Path
from typing import Final

from teatree.agent_sandbox.placement import CaptureLimits
from teatree.agent_sandbox.push_gates import SLOT_WAIT_SECONDS
from teatree.agent_sandbox.slot_hooks import HooksNeverRanError, SlotHooks
from teatree.agent_sandbox.slot_jobs import JobRefusedError, QualityRun
from teatree.utils.git_branch import head_sha
from teatree.utils.git_containment.checkout_content import QualityTool
from teatree.utils.run import CommandFailedError

#: How long each tool may run in its pod; past it the job is stopped and judged nothing.
RUN_SECONDS: Final = {
    QualityTool.VERIFY_GATES: 5400.0,
    QualityTool.PUSH_GATE: 1800.0,
    QualityTool.REVIEW_EVIDENCE: 3600.0,
    QualityTool.REVERT_SWEEP: 7200.0,
    QualityTool.MUTATION_RUN: 3600.0,
    QualityTool.MUTANT_TABLE: 3600.0,
}
PASSED_STATUS: Final = 0
FAILED_STATUS: Final = 1
UNUSABLE_REQUEST_STATUS: Final = 2


class QualityJobs:
    @staticmethod
    def run(tool: str, repo: Path, *, head: str, base: str) -> tuple[int, str]:
        """The exit status and report of *tool* run in a run pod on *repo* at the clean commit *head*."""
        try:
            request = QualityRun(tool, head, base)
        except JobRefusedError as exc:
            return UNUSABLE_REQUEST_STATUS, f"the {tool} checks were not handed to a run pod: {exc}"
        what = f"the {tool} checks"
        checks = SlotHooks(
            what=what,
            subject=f"commit {head}",
            gates=what,
            runner=f"the {tool} job",
            limits=CaptureLimits(SLOT_WAIT_SECONDS, RUN_SECONDS[QualityTool(tool)]),
        )
        try:
            verdict, output = checks.ran(str(repo), request)
        except HooksNeverRanError as exc:
            return FAILED_STATUS, f"{what} reached no verdict on commit {head}: {exc}"
        if verdict.failure:
            return FAILED_STATUS, verdict.detail
        try:
            now = head_sha(str(repo))
        except (OSError, CommandFailedError) as exc:
            now = f"an unreadable commit ({type(exc).__name__})"
        if now != head:
            return FAILED_STATUS, f"{what} passed on commit {head}, but the checkout is now at {now}: no verdict"
        return PASSED_STATUS, f"{output}\n{what} passed in a run pod on commit {head}".lstrip()
