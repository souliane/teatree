"""The superseded reason a finishing claimed task lands with once its ticket's state moved past its phase."""

from typing import TYPE_CHECKING, cast

from teatree.core.modelkit.gate_registry import get_resolver
from teatree.core.modelkit.task_failure_taxonomy import SUPERSEDED_PREFIX

if TYPE_CHECKING:
    from teatree.core.models.task import Task


def superseded_at_completion(task: "Task") -> str:
    """The superseded reason a finishing CLAIMED *task* lands with once its ticket's state moved past it, or ``""``."""
    if (reason := cast("str | None", get_resolver("state_irrelevance_reason")(task))) is None:
        return ""
    return f"{SUPERSEDED_PREFIX}the run finished, but {reason.removeprefix(SUPERSEDED_PREFIX)}"
