import json
from pathlib import Path
from typing import TYPE_CHECKING

from teatree.config import OverlayEntry
from teatree.core.models.ticket_worktree_checks import dispatch_worktree_path
from teatree.core.review.code_review_wording import CODE_REVIEW
from teatree.core.worktree.docs_refresh_scope import batch_for_task
from teatree.quality.docs_scope import DOCS_REFRESH_BRANCH_PREFIX
from teatree.skill_support.demands import DOCS_REFRESH_SKILL

__all__ = ["batch_for_task", "docs_refresh_phase_lines"]

if TYPE_CHECKING:
    from teatree.core.models import Task


def docs_refresh_phase_lines(task: "Task") -> tuple[str, ...]:
    checkout = dispatch_worktree_path(task.ticket)
    batch = batch_for_task(task, root=Path(checkout) if checkout else None)
    repo = batch["repository"].rsplit("/", 1)[-1]
    branch = DOCS_REFRESH_BRANCH_PREFIX + batch["batch_id"]
    resume = OverlayEntry.t3_command(task.ticket.overlay, "workspace ticket")
    return (
        "",
        "PHASE: docs_refresh — one bounded documentation refresh.",
        f"Frozen batch: {json.dumps(batch, sort_keys=True)}",
        (
            f"Create or resume its linked checkout using {resume} "
            f'{task.ticket.issue_url} --repos {repo}:{branch} --description "Weekly documentation refresh".'
        ),
        (
            "Before any edit, independently review and record a normal adequate plan with ticket plan; "
            "do not skip planning, relax a gate or alter the frozen batch."
        ),
        (
            f"Run {DOCS_REFRESH_SKILL} in refresh mode for each selected page. Review its mapped source at main_sha. "
            "Compare its frozen reviewed_at SHA to main_sha. "
            "For introduced or unreviewed pages, read all mapped source. "
            "Report later source changes without advancing the frozen review base. "
            "Edit only selected pages and their review stamps; preserve generated blocks."
        ),
        (
            "Run the documentation checker and normal hooks and commit verified changes. Shipping pushes the branch "
            f"after the {CODE_REVIEW} and opens one draft PR; never merge it."
        ),
        "Return files_modified, commands_executed and the checked-claims report; unchanged pages need a reason.",
    )
