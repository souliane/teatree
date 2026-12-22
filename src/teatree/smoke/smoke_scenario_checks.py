"""The scenario rows of the smoke ticket: one per workflow that broke at a deploy, read by the worker with no model.

The worker fills each row after the merge; the probes are registered under the same ids in the ``WORKER_CHECKS``
table of the connector probes module. Each new regression adds one row here.
"""

from teatree.smoke.smoke_check import Check

ON_BEHALF = "scenario-on-behalf"
RUN_LEASE = "scenario-run-lease"
SCANNER_BUDGETS = "scenario-scanner-budgets"

SCENARIO_CHECKS: tuple[Check, ...] = (
    Check(
        ON_BEHALF,
        "acting in an admin's name",
        "Read whether posting, approving and merging in an admin's name can go through on this box: the "
        "critical:on-behalf row of init's verify stage and the writer's owner-pool row are both ok.",
        "The two rows, read only.",
        "the state of each row, never a token",
        after_merge=True,
    ),
    Check(
        RUN_LEASE,
        "long runs",
        "This run's own tasks kept their leases from the ticket to the merge: no attempt ended lost or expired, and "
        "at least one attempt ended.",
        "This run's task attempts, read only.",
        "the number of attempts ended and of attempts that lost or outlived their lease",
        after_merge=True,
    ),
    Check(
        SCANNER_BUDGETS,
        "scan budgets",
        "No scanner of the factory, the review-channel scan and the merge sweep included, has an open fault from the "
        "last 24 hours, so every pass ended inside its budget.",
        "The scanner fault rows, read only.",
        "the number of open faults and the scanners they name",
        after_merge=True,
    ),
)
