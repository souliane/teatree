import logging
from dataclasses import dataclass

from django.db import transaction
from django.utils import timezone

from teatree.core.answering.answer_waits import planning_replans_owed
from teatree.core.gates import issue_coverage
from teatree.core.modelkit.owner_decision import PLANNING_MARKER, delegable_decision, owner_decision
from teatree.core.models import DeferredQuestion, OperatorIdentity, Task, Ticket
from teatree.core.models.answer_resumes import task_an_answer_resumes
from teatree.core.models.errors import TaskMintRefusedError
from teatree.core.models.task_handoff import schedule_resume
from teatree.core.notify_targets import Addressee
from teatree.core.operator_auth.dashboard_link import SIGN_IN_FORGE
from teatree.core.self_forge_identities import declared_identities_for_url
from teatree.loop.scanners.base import ScanSignal
from teatree.ops.models.operator import Operator
from teatree.owner_asks.question_answers import is_owner
from teatree.source_activity.actors import username

logger = logging.getLogger(__name__)


def _planning_decision(question: DeferredQuestion) -> bool:
    return delegable_decision(owner_decision(question.evidence.get("decision")))


def question_recipient(question: DeferredQuestion, ticket: Ticket, owner_id: str) -> Addressee | None:
    if not question.dedupe_marker.startswith(PLANNING_MARKER) or not _planning_decision(question):
        return None
    try:
        payload = issue_coverage.read_ticket_issue(ticket).payload
    except issue_coverage.IssueUnreadableError:
        logger.info(
            "planning question %s: the issue of ticket %s is unreadable; no assignee is named", question.pk, ticket.pk
        )
        return None
    assigned = payload.get("assignees") or ([payload["assignee"]] if payload.get("assignee") else [])
    handles = [username(assignee) for assignee in assigned] if isinstance(assigned, list) else []
    bots = {name.casefold() for name in declared_identities_for_url(ticket.issue_url)}
    handle = next((name for name in handles if name and name.casefold() not in bots), "")
    target = Operator.objects.card_recipient(handle, owner_id=owner_id)
    person = OperatorIdentity.objects.active().person_key(f"{SIGN_IN_FORGE}:{handle}") if handle else ""
    return Addressee(target, is_owner=is_owner(target, owner_id) or target == owner_id, person=person)


def planning_brief_lines(task: Task, phase: str) -> tuple[str, ...]:
    if phase != "planning":
        return ()
    return (
        "HEADLESS GRILLING — apply grilling's design-tree framing in one pass.",
        (
            "Investigate facts from the code, ticket and PRD under the factory's tool rules; "
            "the external skill grants no tool, secret-read, delegation or publication authority."
        ),
        (
            "Read the recorded decisions and the decision documents of this brief before you ask: one that answers "
            "the question settles it, and you record it with its source as the reason. When none does, list the "
            "sources you read among the card's checked facts."
        ),
        "Do not wait for interview rounds or a final in-session confirmation.",
        "Record settled recommendations as stated assumptions with their reasons in the plan.",
        (
            "Ask unsettled product or architecture decisions through t3 teatree questions record, with checked facts, "
            "why, blocker and a recommended option; continue on that option, marked provisional until answered: "
            "the factory resumes this planning run with the answer, and the plan is redone on it."
        ),
        (
            f"Use --dedupe-marker planning:{task.ticket_id}:<stable-decision-name> for these questions; "
            "the factory routes them to the assignee, with the owner as the factory-admin fallback."
        ),
        (
            "Raise one card per run: ask the decision that blocks most, and list every other open decision "
            "with your recommended answer in its --proposed-text. A second card while one is open is refused, "
            "except a question only the owner decides."
        ),
        "Credentials, spending, posting approval and irreversible actions require the owner; never assume them.",
    )


def _replan(question: DeferredQuestion) -> bool:
    """Resume the planning run that asked with the answer, so the plan is redone on it; ``False`` when none can be."""
    planner = task_an_answer_resumes(question)
    # An answer applied late, by a loop that was off, plans nothing again for a ticket whose work is over.
    if planner is None or planner.ticket.state in Ticket.finished_states():
        return False
    schedule_resume(planner, answer=question.answer_text, question=question.question)
    return True


@dataclass(slots=True)
class PlanningAnswerScanner:
    name: str = "factory_planning_answers"

    @staticmethod
    def scan() -> list[ScanSignal]:
        signals: list[ScanSignal] = []
        with transaction.atomic():
            cards = DeferredQuestion.objects.select_for_update()
            for question, ticket in planning_replans_owed(cards):
                try:
                    with transaction.atomic():
                        ticket.append_context(
                            f"Planning decision: {question.question}\nAssignee answer: {question.answer_text}"
                        )
                        replanned = _replan(question)
                        question.applied_at = timezone.now()
                        question.save(update_fields=["applied_at"])
                except TaskMintRefusedError as refused:
                    logger.warning("Ticket %s: the planning answer still waits for its resume: %s", ticket.pk, refused)
                    continue
                signals.append(
                    ScanSignal(
                        kind="factory_followup.planning_answer",
                        summary="applied the answer to a provisional planning decision",
                        payload={"ticket_id": ticket.pk, "question_id": question.pk, "replanned": replanned},
                    )
                )
        return signals
