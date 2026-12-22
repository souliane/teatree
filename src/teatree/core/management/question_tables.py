"""The rows and plain tables ``questions list`` and ``questions reachability`` print."""

import io
from collections.abc import Mapping
from typing import TypedDict

from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.table_output import print_table


class DeferredQuestionRow(TypedDict):
    """One row of ``t3 <overlay> questions list --json``."""

    id: int
    status: str
    audience: str
    dedupe_marker: str
    question: str
    evidence: Mapping[str, object]
    answer: str
    created_at: str | None
    escalated_at: str | None
    escalation_count: int


class QuestionReachRow(TypedDict):
    """One row of ``t3 <overlay> questions reachability --json``."""

    id: int
    has_subject: bool
    resolvers: dict[str, str]


def deferred_question_rows(rows: list[DeferredQuestion]) -> list[DeferredQuestionRow]:
    return [
        {
            "id": row.pk,
            "status": row.status,
            "audience": row.audience,
            "dedupe_marker": row.dedupe_marker,
            "question": row.question,
            "evidence": row.evidence,
            "answer": row.answer_text,
            "created_at": row.created_at.isoformat() if row.created_at is not None else None,
            "escalated_at": row.escalated_at.isoformat() if row.escalated_at is not None else None,
            "escalation_count": row.escalation_count,
        }
        for row in rows
    ]


def render_reachability_table(rows: list["QuestionReachRow"]) -> str:
    buffer = io.StringIO()
    unreachable = sum(1 for row in rows if not row["resolvers"])
    print_table(
        ["ID", "Subject", "Resolvers"],
        [
            [
                row["id"],
                "yes" if row["has_subject"] else "no",
                ", ".join(f"{name}={verdict}" for name, verdict in sorted(row["resolvers"].items())) or "—",
            ]
            for row in rows
        ],
        title=f"{len(rows)} pending, {unreachable} reachable by no resolver",
        stream=buffer,
        justify=["right", "left", "left"],
    )
    return buffer.getvalue()


def render_questions_table(rows: list[DeferredQuestion]) -> str:
    buffer = io.StringIO()
    escalated = sum(1 for row in rows if row.escalated_at is not None)
    table_rows = [
        [
            row.pk,
            row.status,
            "owner" if row.audience == DeferredQuestion.Audience.ADMIN_QUESTION else "internal",
            f"{row.escalation_count}x" if row.escalated_at is not None else "—",
            row.created_at.isoformat() if row.created_at is not None else "?",
            row.question,
            row.answer_text,
        ]
        for row in rows
    ]
    title = f"{len(rows)} open question(s)"
    if escalated:
        title += f", {escalated} past the age ceiling"
    print_table(
        ["ID", "Status", "Audience", "Escalated", "Created", "Question", "Answer"],
        table_rows,
        title=title,
        stream=buffer,
        justify=["right", "left", "left", "right", "left", "left", "left"],
    )
    return buffer.getvalue()
