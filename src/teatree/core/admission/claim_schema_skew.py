"""The two deploy-order refusals a claim reads: the schema behind this code, and this code behind the schema."""

import logging

from teatree.core.process_freshness import code_behind_schema as _process_code_behind_schema
from teatree.core.schema_readiness import schema_admission_block_reason
from teatree.utils.throttled_log import warn_throttled

logger = logging.getLogger(__name__)


def schema_behind_code() -> bool:
    """Deploy-order gate — refuse admission while the DB lags the running code.

    Applying the schema is a boot-time step separate from the code a process runs, so the
    process can hold code whose models the control DB does not carry. Dispatching into that window crashes the
    agent on the first missing relation; deferring the claim costs one tick and self-heals the moment the
    migrations land.
    """
    reason = schema_admission_block_reason()
    if reason:
        # Throttled: this is the claim hot path and the refusal repeats once per
        # refused claim for as long as the park lasts. The first refusal (and the
        # first after each quiet window) warns, the rest go to debug — the park
        # stays visible at a bounded cadence instead of drowning the log.
        warn_throttled(logger, "task-claim:schema-behind", "task claim deferred: %s", reason)
    return bool(reason)


def code_behind_schema() -> bool:
    """The MIRROR of :func:`schema_behind_code` — refuse while THIS process lags the DB.

    The asymmetry is the whole point, and it is why both names sit adjacent here: the
    checked direction (schema behind code) mostly fails on READ and self-heals one tick
    after ``init`` migrates, while the unchecked one fails DESTRUCTIVELY — the task is
    claimed, an agent runs to completion, and the result is discarded at the record step
    because the in-memory model class predates a ``NOT NULL`` column. Never re-add only
    one of the two.
    """
    reason = _process_code_behind_schema()
    if reason:
        warn_throttled(logger, "task-claim:code-behind", "task claim deferred: %s", reason)
    return bool(reason)
