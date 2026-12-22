from collections.abc import Callable
from dataclasses import replace
from functools import partial

from teatree.agents._runner_options import with_a_fresh_session
from teatree.agents.compaction_guard import CompactionGuard, GuardedHarness
from teatree.agents.harness_dispatch import DispatchHarness
from teatree.agents.runner_failure_taxonomy import is_missing_conversation
from teatree.agents.runner_preparation import PreparedRun
from teatree.agents.runner_refusal_feedback import refusal_follow_up
from teatree.agents.runner_stream import HarnessOutcome
from teatree.agents.session_lineage import remember_lost_conversation
from teatree.core.models import Task


def guarded_run(task: Task, prepared: PreparedRun, dispatch: DispatchHarness, *, phase: str) -> GuardedHarness:
    return GuardedHarness(
        harness=dispatch.harness,
        guard=prepared.compaction_guard,
        name=dispatch.name,
        refusal_check=partial(
            refusal_follow_up,
            task,
            phase=phase,
            harness=dispatch.name,
            route_candidate_index=dispatch.route_candidate_index,
        ),
    )


def drive_with_resume_recovery(
    task: Task, prepared: PreparedRun, *, harness: str, drive: Callable[[PreparedRun], HarnessOutcome]
) -> HarnessOutcome:
    resume = prepared.options.resume
    try:
        return drive(replace(prepared, options=replace(prepared.options)))
    except Exception as exc:
        if not resume or not is_missing_conversation(exc):
            raise

    remember_lost_conversation(task, resume)
    options = with_a_fresh_session(prepared.options, task, harness=harness)
    return drive(replace(prepared, options=options, compaction_guard=CompactionGuard()))
