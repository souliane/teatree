"""Which coordinator run dispatched a task: a tag on its reason, stamped from the run's own environment."""

import os
from collections.abc import Mapping

DISPATCH_ORIGIN_ENV = "T3_DISPATCHED_BY_TASK"


def dispatch_origin_tag(task_id: int) -> str:
    return f"[dispatched by coordinator task {task_id}] "


def stamp_dispatch_origin(reason: str, environ: Mapping[str, str] | None = None) -> str:
    """*reason* tagged with the coordinator run that is creating the task, else unchanged."""
    task_id = (os.environ if environ is None else environ).get(DISPATCH_ORIGIN_ENV, "").strip()
    return f"{dispatch_origin_tag(int(task_id))}{reason}" if task_id.isdigit() else reason
