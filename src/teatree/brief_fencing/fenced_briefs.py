from collections.abc import Callable

from teatree.brief_fencing.untrusted_text import adopt_stored_fences, fenced_run
from teatree.core.models import Task
from teatree.ops.models import AgentRunProvenance


def build_fenced_briefs(
    task: Task, build_prompt: Callable[[], str], build_system: Callable[[], str]
) -> tuple[str, str]:
    with fenced_run() as run:
        prompt = adopt_stored_fences(build_prompt(), run)
        system = adopt_stored_fences(build_system(), run)
    AgentRunProvenance.objects.record_brief(task, run)
    return prompt, system
