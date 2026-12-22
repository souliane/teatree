"""The harness session a run is in, stored on its own session row the moment the run has one."""

from django.db import transaction
from django.db.models import Count

from teatree.core.modelkit.session_ids import SERVER_SESSION_ID_RE
from teatree.core.models import Session, Task
from teatree.core.models.task_claim_identity import locked_run_task


@transaction.atomic
def store_session_pointer(task: Task, session_id: str) -> bool:
    """Point *task*'s own session row at *session_id*; a row another task shares, or a non-server id, is left alone."""
    if not task.session_id or not SERVER_SESSION_ID_RE.match(session_id):
        return False
    if locked_run_task(task, allow_unclaimed=True) is None:
        return False
    own = Session.objects.annotate(task_count=Count("tasks")).filter(pk=task.session_id, task_count=1)
    return own.exclude(agent_id=session_id).update(agent_id=session_id) == 1
