"""What only the worker can run for the smoke ticket: the connectors that offer probes, and the worker's own checks.

The smoke ticket renders a read row and a write-back row for each connector in :data:`CONNECTORS`, and the follow-up
fills each check of :data:`WORKER_CHECKS` from the worker's own run: the key is the check id, the value is the function
that reads the run's context (its ticket and the places the ticket names) and answers.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final

from teatree.loop.incoming_event_handling import MERGE_REQUEST_CHANGED, NOTE_ADDED, PIPELINE_FINISHED
from teatree.smoke.colleague_review_probe import colleague_review_path
from teatree.smoke.coordinator_probes import coordinator_is_answering, unknown_sender_is_refused
from teatree.smoke.live_probes import LiveProbes
from teatree.smoke.mcp_access_probe import mcp_access
from teatree.smoke.previous_run_probe import previous_run_reclaimed
from teatree.smoke.smoke_effect_checks import EFFECT_PROBES
from teatree.smoke.smoke_scenario_checks import ON_BEHALF, RUN_LEASE, SCANNER_BUDGETS
from teatree.smoke.smoke_scenario_probes import on_behalf_ready, run_kept_its_lease, scanners_within_budget
from teatree.smoke.worker_host_probes import WorkerHostProbes, control_db
from teatree.smoke.worker_probes import (
    ProbeResult,
    RunContext,
    WorkerProbe,
    event_effect,
    ship_ran_after_the_last_wake,
    slack_mention_answered,
    slack_user_read,
)


@dataclass(frozen=True, slots=True)
class Connector:
    """A connector that offers a read probe and a write-back probe on the smoke ticket."""

    key: str
    label: str
    read_command: str
    write_back_command: str
    run: Callable[[str], ProbeResult]


#: The connectors whose probes the smoke ticket renders; none is built in.
CONNECTORS: Final[tuple[Connector, ...]] = ()

_LIVE = LiveProbes()
_HOST = WorkerHostProbes()

WORKER_CHECKS: Final[Mapping[str, WorkerProbe]] = {
    "slack-read-user-token": slack_user_read,
    "event-merge-request": event_effect(MERGE_REQUEST_CHANGED),
    "event-note": event_effect(NOTE_ADDED),
    "event-pipeline": event_effect(PIPELINE_FINISHED),
    "event-wakes-ship": ship_ran_after_the_last_wake,
    "coord-level": unknown_sender_is_refused,
    "coord-down": coordinator_is_answering,
    "slack-mention": slack_mention_answered,
    "dashboard": _HOST.dashboard,
    "admin-pages": _HOST.admin_pages,
    "control-db": control_db,
    "loops": _HOST.loops,
    "model-routes": _HOST.model_routes,
    "slot-ready": _HOST.slot_ready,
    "mcp-access": mcp_access,
    "previous-run-reclaimed": previous_run_reclaimed,
    "live-list": _LIVE.list_sessions,
    "live-inspect": _LIVE.inspect,
    "live-steer": _LIVE.steer,
    "live-follow-up": _LIVE.follow_up,
    "live-pause": _LIVE.pause,
    "live-resume": _LIVE.resume,
    "colleague-review-path": colleague_review_path,
    ON_BEHALF: on_behalf_ready,
    RUN_LEASE: run_kept_its_lease,
    SCANNER_BUDGETS: scanners_within_budget,
    **EFFECT_PROBES,
}

__all__ = ["CONNECTORS", "WORKER_CHECKS", "ProbeResult", "RunContext", "WorkerProbe"]
