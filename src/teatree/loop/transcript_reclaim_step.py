"""The disk ladder's transcript step: delete what the shared classifier calls expired.

The step never starts a dream pass. A transcript that is still waiting for one is kept
until its session's inactivity expires it, and one open work would resume is kept until it is not.
"""

from teatree.loop.mechanical_plan import GIB, FreePlan
from teatree.loops.dream.transcript_sweep import RECLAIM_SWEEP, sweep_transcripts


def reclaim_old_transcripts(plan: FreePlan, *, deadline: float) -> float:
    """Run one bounded transcript sweep and return the GiB it freed; an unfinished sweep defers the step."""
    from teatree.agents.session_lineage import conversations_open_work_resumes

    result = sweep_transcripts(RECLAIM_SWEEP, resumable=conversations_open_work_resumes(), deadline=deadline)
    plan.steps.append(f"  → {result.summary}")
    if result.more:
        plan.unfinished = result.stopped
    return result.freed_bytes / GIB


__all__ = ["reclaim_old_transcripts"]
