"""The smoke rows that prove each loop and automation the factory relies on by its effect, never by being switched on.

:data:`EFFECTS` is the one table. Its rows become the smoke ticket's checks (:data:`EFFECT_CHECKS`) and the worker's
probes (:data:`EFFECT_PROBES`); every loop of the registry has a row, and every automation the admins rely on is
named in :data:`RELIED_ON` with the check that proves it. A row with no probe says why a deploy cannot prove it,
and the worker records it as not testable yet with that reason. ``loops`` names the registry loops a row proves.
"""

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Final

from teatree.core.modelkit.phases import (
    ARCHITECTURAL_REVIEW_PHASE,
    BACKLOG_SWEEP_PHASE,
    DOGFOOD_SMOKE_PHASE,
    SCANNING_NEWS_PHASE,
)
from teatree.core.models.mode_shape import BACKUP_LOOP
from teatree.smoke import effect_probes as probes
from teatree.smoke.effect_window import EffectWindow
from teatree.smoke.smoke_check import Check
from teatree.smoke.smoke_rubric import NOT_TESTABLE, ProbeResult
from teatree.smoke.worker_probes import RunContext, WorkerProbe

EFFECT_PREFIX = "effect-"
_SAFE_OBJECT = "The factory's own records of it, read only."
_EVIDENCE = "the counts of work waiting and done, and when its last window fell against the deploy"


@dataclass(frozen=True, slots=True)
class Effect:
    subject: str
    proves: str
    probe: Callable[[EffectWindow], ProbeResult] | None = None
    unprovable: str = ""
    loops: tuple[str, ...] = ()

    @property
    def id(self) -> str:
        return f"{EFFECT_PREFIX}{self.subject}"

    @property
    def check(self) -> Check:
        act = f"The worker reads what {self.subject} produced in its last window: {self.proves}."
        if self.probe is None:
            act += f" A deploy cannot prove it: {self.unprovable}."
        return Check(self.id, self.subject, act, _SAFE_OBJECT, _EVIDENCE, after_merge=True)

    def answer(self, _context: RunContext) -> ProbeResult:
        if self.probe is None:
            return ProbeResult(NOT_TESTABLE, f"a deploy cannot prove it: {self.unprovable}")
        return self.probe(EffectWindow.current())


def _scheduled(loop: str, phase: str, what: str) -> Effect:
    return Effect(
        loop.replace("_", "-"),
        f"it queued its {what} task in its window, or each tick named why none was owed",
        probes.phase_task_queued(loop, phase),
        loops=(loop,),
    )


_NEEDS_A_PERSON = "it acts only on what a person does first"

EFFECTS: tuple[Effect, ...] = (
    Effect(
        "dream",
        "the nightly pass ran, and the lessons waiting for work reached the admins on a posted digest card",
        probes.dream_lessons_reach_a_card,
        loops=("dream",),
    ),
    Effect(
        "evals",
        "the running commit has a full eval baseline that graded every scenario and failed none",
        probes.evals_measure_the_running_commit,
        loops=("evals",),
    ),
    Effect(
        "admin-cards",
        "every admin card older than half an hour reached Slack",
        probes.admin_cards_reach_slack,
        loops=("inbox",),
    ),
    Effect("card-answers", "no admin answer of the last day failed to apply", probes.card_answers_applied),
    Effect(
        "db-backup",
        "a non-empty control-database snapshot was written in its window",
        probes.MarkerProbes.backup_written,
        loops=(BACKUP_LOOP,),
    ),
    Effect(
        "housekeeping",
        "a main clone was pulled in its window",
        probes.MarkerProbes.clones_pulled,
        loops=("housekeeping",),
    ),
    Effect(
        "resource-pressure",
        "the host's disk and memory were measured in its window",
        probes.MarkerProbes.pressure_measured,
        loops=("resource_pressure",),
    ),
    Effect(
        "intake",
        "a complete scan of the intake projects ended in its window",
        probes.MarkerProbes.intake_read_the_forge,
        loops=("issue_implementer",),
    ),
    Effect(
        "dispatch",
        "admitted work that waited longer than its window was claimed",
        probes.dispatch_claims_waiting_work,
        loops=("dispatch",),
    ),
    Effect(
        "merge-request-care",
        "every open own merge request was read in the last hour and none sits red past the bound with no action",
        probes.merge_requests_cared_for,
        loops=("ship",),
    ),
    _scheduled("arch_review", ARCHITECTURAL_REVIEW_PHASE, "architectural review"),
    _scheduled("backlog_sweep", BACKLOG_SWEEP_PHASE, "backlog sweep"),
    _scheduled("dogfood", DOGFOOD_SMOKE_PHASE, "dogfood smoke"),
    _scheduled("news", SCANNING_NEWS_PHASE, "news scan"),
    Effect(
        "review",
        "a colleague's review request or a new head of an own merge request got a review task",
        unprovable=f"{_NEEDS_A_PERSON}, a colleague's request, and the review itself costs model tokens",
        loops=("review",),
    ),
    Effect(
        "tickets",
        "each ticket moved with its issue and merge request",
        unprovable="its input is the forge's state, so a day with nothing moving leaves nothing to compare",
        loops=("tickets",),
    ),
    Effect(
        "directive-loop",
        "an admin directive was activated",
        unprovable=f"{_NEEDS_A_PERSON}, an admin's directive",
        loops=("directive_loop",),
    ),
    Effect(
        "docs-refresh",
        "the docs refresh task ran",
        unprovable="it runs weekly and costs model tokens",
        loops=("docs_refresh",),
    ),
    Effect(
        "smoke-short",
        "the nightly short smoke tier ran its scripted scenarios and filed a fix ticket for each failed step",
        unprovable="its scenarios run in one transaction it rolls back, so only the fix tickets of failed steps stay",
        loops=("smoke_short",),
    ),
    Effect(
        "snapshot-warmer",
        "the database snapshot of each import configuration was refreshed",
        unprovable="it writes a snapshot file and keeps no record to read",
        loops=("snapshot_warmer",),
    ),
    Effect(
        "auto-start",
        "an issue an admin labelled, assigned or approved started planning",
        unprovable=f"{_NEEDS_A_PERSON}, an admin's label, assignment or answer, and planning costs model tokens",
    ),
    Effect(
        "review-requests",
        "a ready merge request got its review request",
        unprovable="it waits for a merge-safe cold review, which costs model tokens, or an admin's answer",
    ),
    Effect(
        "review-nags",
        "an open review request past its gap got its reminder",
        unprovable="it needs an open request older than its gap, and Slack refuses a second reminder within a day",
        loops=("followup",),
    ),
    Effect(
        "slack-filing",
        "an admin's message asking for work became an issue",
        unprovable=f"{_NEEDS_A_PERSON}, an admin's message, and the filer is a model task",
    ),
    Effect(
        "worker-health", "the worker's poll wrote its heartbeat in the last five minutes", probes.worker_heartbeat_fresh
    ),
    Effect(
        "coordinator-watch",
        "the coordinator watch recorded its pass",
        unprovable="a pass is recorded only after an admin's yes, and the watch is skipped while the admins are away",
    ),
    Effect(
        "pr-sweep",
        "the merge sweep merged, updated or skipped each open merge request",
        unprovable="it leaves a record only when a merge request was green, behind or skipped that day",
    ),
    Effect(
        "worktree-sweep",
        "dead worktree rows were released",
        unprovable="it deletes the rows and keeps no record of the deletion",
    ),
    Effect(
        "followup-sync",
        "the follow-up sync of merge request states ran",
        unprovable="it runs only by hand and keeps its last run in process memory",
    ),
)

EFFECT_CHECKS: tuple[Check, ...] = tuple(effect.check for effect in EFFECTS)
EFFECT_PROBES: Final[Mapping[str, WorkerProbe]] = {effect.id: effect.answer for effect in EFFECTS}

#: Each automation the admins rely on, by name, and the smoke check that proves it by its effect.
RELIED_ON: Final[Mapping[str, str]] = {
    "intake": "effect-intake",
    "auto-start": "effect-auto-start",
    "follow-up of own merge requests": "effect-merge-request-care",
    "merge request care": "effect-merge-request-care",
    "review requests": "effect-review-requests",
    "review nags": "effect-review-nags",
    "slack filing": "effect-slack-filing",
    "admin cards": "effect-admin-cards",
    "card answers": "effect-card-answers",
    "dreaming": "effect-dream",
    "evals": "effect-evals",
    "backlog sweep": "effect-backlog-sweep",
    "db backups": "effect-db-backup",
    "work dispatch": "effect-dispatch",
    "worker health watch": "effect-worker-health",
    "coordinator watch": "effect-coordinator-watch",
    "pr sweep": "effect-pr-sweep",
    "worktree sweep": "effect-worktree-sweep",
    "followup sync": "effect-followup-sync",
    "coordinator answers": "coord-down",
    "slack mentions": "slack-mention",
    "forge events": "event-wakes-ship",
    "colleague reviews": "colleague-review-path",
    "scanner budgets": "scenario-scanner-budgets",
    "previous run teardown": "previous-run-reclaimed",
}
