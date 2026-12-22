"""The default-branch jobs the overlay reacts to: one table, read by the job replay and by the one success handler."""

from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.event_handler_types import EventHandler
from teatree.loop.scanners.event_reactions.loops import HOUSEKEEPING_LOOP

if TYPE_CHECKING:
    from teatree.core.models.incoming_event import IncomingEvent

type JobReaction = Callable[[IncomingEvent], list[ScanSignal]]

#: (project path, job name) to the reaction run when that job succeeds on the default branch; none is built in.
REACTIONS: Mapping[tuple[str, str], JobReaction] = {}

REPLAYED_JOBS: Mapping[str, frozenset[str]] = {
    project: frozenset(job for (named, job) in REACTIONS if named == project) for project, _ in REACTIONS
}


def react_to_the_job(event: "IncomingEvent") -> list[ScanSignal]:
    reaction = REACTIONS.get((event.channel_ref, str((event.payload_json or {}).get("build_name") or "")))
    return reaction(event) if reaction is not None else []


JOB_SUCCEEDED = EventHandler(
    source="gitlab",
    event_name="build",
    actions=frozenset({"success"}),
    loop=HOUSEKEEPING_LOOP,
    handle=react_to_the_job,
)
