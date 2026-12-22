"""What an ask led to, read from durable rows: its conversation, its tasks, their escalations and owner questions.

Nothing here is stored a second time, so a restart or an empty scratch volume reads the same links back.
"""

from typing import TypedDict

from teatree.core.models.deferred_question import DeferredQuestion
from teatree.ops.models.owner_ask import OwnerAsk
from teatree.ops.models.owner_ask_dispatch import task_tree


class AskLinks(TypedDict):
    conversation_ticket: int | None
    tasks: list[int]
    escalation_requests: list[int]
    owner_questions: list[int]


def links_of(ask: OwnerAsk) -> AskLinks:
    tasks = task_tree(ask.task_id)
    questions = DeferredQuestion.objects.filter(parked_task_id__in=tasks).order_by("pk")
    escalations = [row.pk for row in questions if isinstance(row.evidence, dict) and "escalation" in row.evidence]
    return {
        "conversation_ticket": _conversation(ask),
        "tasks": tasks,
        "escalation_requests": escalations,
        "owner_questions": [row.pk for row in questions if row.pk not in escalations],
    }


def links_line(links: AskLinks) -> str:
    def named(noun: str, ids: list[int]) -> str:
        return f"{noun} {', '.join(map(str, ids))}" if ids else f"no {noun}"

    conversation = links["conversation_ticket"]
    return "; ".join(
        [
            f"conversation ticket {conversation}" if conversation else "no conversation ticket",
            named("tasks", links["tasks"]),
            named("escalation requests", links["escalation_requests"]),
            named("owner questions", links["owner_questions"]),
        ]
    )


def _conversation(ask: OwnerAsk) -> int | None:
    tickets = [ask.ticket, ask.task.ticket if ask.task else None]
    return next((ticket.pk for ticket in tickets if ticket is not None and ticket.is_conversation()), None)
