"""An answer the contract refuses is never lost: it is kept, told to its author and paged to the owner."""

import hashlib
from collections.abc import Callable

from teatree.core.factory.withheld_page import page_withheld_answer
from teatree.core.modelkit.shorthand_repair import without_internal_shorthand
from teatree.core.models import DeferredQuestion, DeferredQuestionAudit, Task
from teatree.core.owner_dm.admin_post_contract import AdminPostRefusedError
from teatree.core.question_heal import record_withheld

MARKER = "answer-withheld:"
FED_BACK_ACTION = "fed_back"
_DIGEST_CHARS = 12


def withhold_refused_answer(task: Task, text: str, refused: AdminPostRefusedError) -> None:
    """Keep the refused *text* as a row its author is told about, and page the owner with it and the reason."""
    reasons = without_internal_shorthand("; ".join(str(problem) for problem in refused.problems))
    digest = hashlib.sha256(text.encode()).hexdigest()[:_DIGEST_CHARS]
    record_withheld(
        f"Answer withheld ({reasons}):\n\n{text}",
        [reasons],
        parked_task=task,
        task_session=task.session,
        dedupe_marker=f"{MARKER}{task.pk}:{digest}",
    )
    page_withheld_answer(reasons, text, digest)


def open_withheld_answers() -> int:
    """How many withheld answers still wait for their author to send them again."""
    return DeferredQuestion.objects.filter(
        dedupe_marker__startswith=MARKER, answered_at__isnull=True, dismissed_at__isnull=True
    ).count()


def withheld_feedback_lines(
    task: Task, *, fits: Callable[[str], bool] | None = None, maximum_bytes: int | None = None
) -> tuple[str, ...]:
    """What the author is told once about its withheld answers, so its next turn sends them in a form that passes."""
    waiting = (
        DeferredQuestion.objects.filter(
            parked_task=task, dedupe_marker__startswith=MARKER, answered_at__isnull=True, dismissed_at__isnull=True
        )
        .exclude(audits__action=FED_BACK_ACTION)
        .order_by("-created_at", "-pk")
    )
    lines: list[str] = []
    prefix = "Your earlier answer was withheld, so the owner has not read it"
    for row in waiting:
        line = f"{prefix}: {row.question}"
        note = "told to its author"
        if maximum_bytes is not None and len(line.encode()) > maximum_bytes:
            line = f"{prefix}. Find the full draft and reason in internal question {row.pk} (`questions list --json`)."
            note = "told to its author by reference"
        if fits is not None and not fits(line):
            break
        lines.append(line)
        DeferredQuestionAudit.objects.create(question=row, action=FED_BACK_ACTION, note=note)
    return tuple(lines)
