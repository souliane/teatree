"""Loop-side assembly of the admission-governor decision.

The pure decision lives in :mod:`teatree.core.admission_governor`; this module wires
its signals from the loop layer (where the resource readers and the task queue live)
and makes the verdict VISIBLE. It is asked at the moment of an admission decision —
event-driven, never a polling timer — and it never consults a model.
"""

import logging

from teatree.core.admission_governor import (
    AdmissionDecision,
    QuotaSignal,
    SupplementalAdmissionSignals,
    decide_admission,
    pressure_for,
    read_machine_signal,
    read_quota_signal,
)
from teatree.core.factory.yield_gate import YIELD_WINDOW, read_yield_signal
from teatree.core.telemetry.admission import record_admission_decision
from teatree.request_cache import request_scope

logger = logging.getLogger(__name__)


@request_scope()  # the ceiling and the pressure each resolve settings; one resolution per verdict
def governor_verdict() -> AdmissionDecision | None:
    """The live admission verdict, or ``None`` when the probe is unavailable.

    ``None`` means "the governor has no opinion" — the caller keeps its pre-governor
    behaviour. That is the degraded path (a signal read raised), never a silent denial: a
    governor that cannot read its own signals must not wedge the factory.
    """
    try:
        quota = read_quota_signal()
        decision = decide_admission(
            quota=quota,
            machine=read_machine_signal(),
            signals=SupplementalAdmissionSignals(yield_signal=read_yield_signal()),
        )
    except Exception:
        logger.exception("admission governor probe failed — it gives no verdict")
        return None
    if isinstance(quota, QuotaSignal):
        try:
            record_admission_decision(decision=decision, pressure=pressure_for(quota=quota), lane="loop")
        except Exception:
            # Observability must never become an admission brake.
            logger.exception("admission telemetry failed; retaining the computed verdict")
    if not decision.admit:
        # Never silent: a governor that refuses without saying so hides a dead loop.
        logger.warning("admission governor DENIED a new admission: %s", decision.reason)
    return decision


__all__ = ["YIELD_WINDOW", "governor_verdict", "read_yield_signal"]
