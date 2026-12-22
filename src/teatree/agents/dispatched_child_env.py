"""The env a dispatched agent child starts with: the test-worker cap shared by the live agents, and its phase."""

from teatree.agents._runner_env import with_test_worker_cap
from teatree.config.write_authority import CONFIG_WRITE_PHASE_ENV
from teatree.core.models import Task
from teatree.utils.agent_spawn_marker import dispatched_agent_env


def capped_dispatch_env(task: Task, env: dict[str, str] | None) -> dict[str, str]:
    capped = with_test_worker_cap(env, active_agents=active_agent_count())
    return {
        **(capped or {}),
        **dispatched_agent_env(),
        CONFIG_WRITE_PHASE_ENV: task.phase,
    }


def active_agent_count() -> int:
    """Live headless agents in flight — the divisor for the test-worker budget."""
    return max(1, Task.objects.claimed_agent_count())
