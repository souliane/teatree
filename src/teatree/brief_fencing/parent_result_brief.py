import json

from teatree.brief_fencing.cold_review_result import is_cold_review, structured_result
from teatree.brief_fencing.untrusted_text import fence
from teatree.core.models import Task


def parent_result_brief(task: Task, parts: list[str], result: object) -> str:
    if is_cold_review(task.phase):
        structured = structured_result(result)
        return fence("maker structured result", json.dumps(structured, indent=2, sort_keys=True)) if structured else ""
    return fence("parent task result", "\n".join(parts)) if parts else ""
