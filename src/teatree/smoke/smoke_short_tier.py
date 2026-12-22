"""The short smoke tier: scripted scenarios with no human and no merge, each step held to its own time budget.

The tier runs in one transaction it rolls back, so none of its rows stays and nothing it would send leaves the box.
"""

import logging
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta
from typing import Final

from django.db import transaction
from django.utils import timezone

from teatree.core.answering.appliers import apply_answered
from teatree.core.asking.ladder import ask
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import Session, Task, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.smoke import smoke_rubric
from teatree.smoke.smoke_fix_ticket import file_fix_ticket
from teatree.smoke.smoke_ticket import run_id

logger = logging.getLogger(__name__)

CARD_PREFIX: Final = "factory-smoke-short:"
ADMIN_QUESTION, CARD_ROUND_TRIP, LOST_RUNNER = "short-admin-question", "short-card-round-trip", "short-lost-runner"
#: The seconds each step may take; a slower step failed, whatever it reached.
BUDGET_SECONDS: Final = {ADMIN_QUESTION: 5.0, CARD_ROUND_TRIP: 10.0, LOST_RUNNER: 10.0}
_RUNNER = "smoke-short-tier-runner"


@dataclass(slots=True)
class _Scene:
    run: str
    card: DeferredQuestion | None = None


@dataclass(frozen=True, slots=True)
class StepResult:
    id: str
    capability: str
    tested: str
    seconds: float
    failing: str

    @property
    def entry(self) -> smoke_rubric.Entry:
        evidence = f"{self.seconds:.1f}s of a {BUDGET_SECONDS[self.id]:.0f}s budget" + (
            f": {self.failing}" if self.failing else ""
        )
        result = smoke_rubric.FAILED if self.failing else smoke_rubric.WORKED
        return smoke_rubric.Entry(self.id, self.capability, self.tested, result, evidence, "")


def _admin_question(scene: _Scene) -> str:
    card = QuestionCard(
        decision=AdminDecision.ARCHITECTURE,
        checked=("The short smoke tier asks this question and answers it within its own run.",),
        blocker="Nobody has to answer it.",
        why="It proves a question for the admins is recorded for them.",
        about=CardSubject.factory("The short smoke tier"),
        if_unanswered="The tier answers it itself before it ends.",
    )
    scene.card = ask("Does a question reach the admins?", card=card, marker=f"{CARD_PREFIX}{scene.run}").row
    if scene.card.audience != DeferredQuestion.Audience.ADMIN_QUESTION:
        return "the question was recorded as an internal note, not for the admins"
    return "the question was settled before an admin saw it" if scene.card.answered_at is not None else ""


def _card_round_trip(scene: _Scene) -> str:
    if scene.card is None:
        return "no question was asked, so none could be answered"
    scene.card.apply_answer("Noted.", resolved_via=DeferredQuestion.ResolvedVia.OPERATOR)
    apply_answered(question_ids=[scene.card.pk])
    scene.card.refresh_from_db()
    return "" if scene.card.applied_at is not None else "the answer was recorded but no reader applied it"


def _lost_runner(scene: _Scene) -> str:
    ticket = Ticket.objects.create(overlay=FACTORY_OVERLAY, extra={"smoke_short_tier": scene.run})
    task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
    task.claim(claimed_by=_RUNNER, claimed_by_session=f"{_RUNNER}:{scene.run}")
    Task.objects.filter(pk=task.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
    Task.objects.filter(pk=task.pk).reclaim_orphaned_claims()
    task.refresh_from_db()
    return "" if task.status == Task.Status.PENDING else f"the work a lost runner held stayed {task.status}"


_STEPS: Final[tuple[tuple[str, str, str, Callable[[_Scene], str]], ...]] = (
    (ADMIN_QUESTION, "admin question", "A question for the admins is recorded as a card for them.", _admin_question),
    (CARD_ROUND_TRIP, "card round trip", "An admin's answer to that card is applied by its reader.", _card_round_trip),
    (LOST_RUNNER, "lost runner", "Work whose runner stopped renewing its lease is offered again.", _lost_runner),
)


def apply_answer(row: DeferredQuestion) -> bool:
    return row.dedupe_marker.startswith(CARD_PREFIX)


def run_short_tier(run: str) -> tuple[StepResult, ...]:
    """Each step in order, timed, in one transaction rolled back at the end; a step that raised failed."""
    scene, results = _Scene(run), []
    with transaction.atomic():
        for step_id, capability, tested, step in _STEPS:
            started = time.monotonic()
            try:
                with transaction.atomic():
                    failing = step(scene)
            except Exception as exc:  # a step's failure is its result, and the tier goes on to the next step
                logger.warning("smoke short tier: the step %s stopped", step_id, exc_info=True)
                failing = f"the step stopped: {type(exc).__name__}"
            seconds = time.monotonic() - started
            if not failing and seconds > BUDGET_SECONDS[step_id]:
                failing = "it took longer than its budget"
            results.append(StepResult(step_id, capability, tested, seconds, failing))
        transaction.set_rollback(True)
    return tuple(results)


def short_run(target: str, *, started_by: str = "") -> str:
    """A short tier's run id: it ends in the deployed version or the schedule that started it, or in neither."""
    return f"{run_id(target, timezone.localdate())}-short" + (f"-{started_by}" if started_by else "")


def summary(results: tuple[StepResult, ...], filed: list[str]) -> str:
    worked = sum(not result.failing for result in results)
    return f"{worked} of {len(results)} steps worked, {len(filed)} fix tickets filed"


def run_and_file(host: CodeHostBackend, run: str, target: str, image: str) -> tuple[tuple[StepResult, ...], list[str]]:
    """Run the tier as *run*, then file one fix ticket per failed step; the results and the tickets filed now."""
    results = run_short_tier(run)
    header = smoke_rubric.Header(run, f"{timezone.localdate():%Y-%m-%d}", image, target)
    failed = [result.entry for result in results if result.failing]
    return results, [url for entry in failed if (url := file_fix_ticket(host, header, entry))]
