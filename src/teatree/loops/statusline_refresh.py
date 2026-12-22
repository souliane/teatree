"""The retired statusline-render chain: a run an earlier image queued drains here instead of failing."""

from django.tasks import task

from teatree.task_queues import LOOPS_QUEUE


@task(queue_name=LOOPS_QUEUE)
def render_statusline() -> dict[str, str]:
    return {"status": "retired"}
