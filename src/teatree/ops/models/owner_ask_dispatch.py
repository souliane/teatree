import datetime as dt

from django.db import models, transaction
from django.utils import timezone

from teatree.agents.result_schema_restating import RESTATED_FACTS_KEY
from teatree.core.modelkit.task_failure_taxonomy import (
    FailureKind,
    RecoveryStrategy,
    is_environmental,
    recovery_strategy,
)
from teatree.core.models import Session, Task, Ticket
from teatree.core.models.approval_policy import OWNER_MESSAGE_FILING
from teatree.core.models.row_plan_store import register_row_plans
from teatree.core.models.task_cancel_source import record_cancel
from teatree.core.models.ticket_start_record import LoopRowKind, register_loop_row_kind
from teatree.ops.models.operator import Operator
from teatree.ops.models.owner_ask import OwnerAsk
from teatree.ops.models.owner_ask_confirmation import (
    BUILD_PHASE,
    RESTATING_PHASE,
    Confirmation,
    owner_said_yes_to,
    plan_decided,
    plan_remedy,
)
from teatree.ops.models.owner_ask_filters import worked_since
from teatree.ops.models.owner_ask_message import OwnerAskMessage, is_a_message_an_admin_sent
from teatree.ops.models.owner_ask_values import Evidence, RestateFacts
from teatree.ops.models.owner_ask_vocabulary import (
    NOT_PROGRESS,
    RAISED_BY_A_LOOP,
    Actor,
    AskOrigin,
    AskSource,
    AskState,
    EventKind,
    RefKind,
)
from teatree.owner_asks.owner_ask_pointer import ASKS_COMMAND, FILING_ROW_KIND
from teatree.owner_asks.owner_ask_settings import stall_after_minutes
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.command_redaction import scrub
from teatree.utils.url_slug import SYNTHETIC_LOOP_UMBRELLA_URL

WORKER_STEPS = (AskState.ASKED, AskState.PLANNED, AskState.IN_FLIGHT)
DISPATCHER = "owner-ask-dispatch"
FILING_PHASE = "restating"
#: The kind of the loop row an ask's worker runs on: its anchor fragment reads ``owner-ask=<pk>``.
ASK_ROW_KIND = "owner-ask"
# A task tree deeper than this is a loop in the data, not a delegation chain.
_MAX_DEPTH = 32


def worker_halted_for_good(task: Task | None, *, can_restate_plan: bool = False) -> bool:
    kind = task.failure_kind if task is not None and task.status == Task.Status.FAILED else ""
    if not kind or (kind == FailureKind.PLAN_MISSING and can_restate_plan):
        return False
    return recovery_strategy(kind) is RecoveryStrategy.HALT and not is_environmental(kind)


class DispatchOutcome(models.TextChoices):
    RUNNING = "running"
    DONE = "done"
    WORKER_LOST = "worker_lost"
    UNCHANGED = "unchanged"


def _is_an_ask_an_admin_raised(pk: int) -> bool:
    return OwnerAsk.objects.filter(pk=pk, origin=AskOrigin.OWNER, asker__in=Operator.objects.admins()).exists()


def _is_an_obligation_a_loop_raised(pk: int) -> bool:
    return OwnerAsk.objects.filter(pk=pk, origin__in=RAISED_BY_A_LOOP).exists()


def _is_a_follow_up_a_peer_recorded(pk: int) -> bool:
    return OwnerAsk.objects.filter(pk=pk, origin=AskOrigin.PEER, source=AskSource.OBLIGATION).exists()


register_loop_row_kind(
    ASK_ROW_KIND,
    LoopRowKind(_is_an_ask_an_admin_raised, _is_an_obligation_a_loop_raised, _is_a_follow_up_a_peer_recorded),
)
register_row_plans(ASK_ROW_KIND, plan_decided, plan_remedy)
register_loop_row_kind(FILING_ROW_KIND, LoopRowKind(is_a_message_an_admin_sent))


def _owner_pointers(ask: OwnerAsk) -> str:
    refs = ", ".join(
        dict.fromkeys(scrub(message.read_pointer) for message in ask.messages.select_related("pending_chat_injection"))
    )
    return (
        f"The owner's own words are not stored: read them at {refs} when the summary is not enough.\n" if refs else ""
    )


def _task_lines(ask: OwnerAsk, confirmation: Confirmation) -> str:
    raised = "The owner asked" if ask.is_owner_ask else f"{scrub(ask.raised_by)} raised this obligation"
    asked = f"{raised}:\n{scrub(ask.in_force_version().statement)}"
    if (plan := confirmation.plan) is not None:
        return (
            f"The owner asked, and {plan.confirmed_by} confirmed at {plan.confirmed_at:%Y-%m-%d %H:%M} UTC the plan "
            f"(v{plan.version}) the factory read from it:\n{scrub(plan.reading)}\n"
            "Build exactly this plan and nothing beyond it."
        )
    if confirmation.build_refusal is None:
        return asked
    correction = confirmation.correction
    corrected = (
        f"The person corrected your last reading (v{correction.version}): read their reply at {correction.reply} "
        "and restate once more. "
        if correction is not None
        else ""
    )
    return (
        f"{asked}\nNobody has confirmed how the factory reads this ask, so you may not build: read what you need "
        "(code, tickets, logs) and write no file, branch, merge request or ticket. "
        f"Restate it with `{confirmation.restate_command}`; the person confirms it on a card, and only then a build "
        f"worker starts. {corrected}An ask that only needs a report is answered with note, snippet or file evidence "
        "and raises no card; merge request evidence is refused until the reading is confirmed, except a merged "
        "merge request of the ask's ticket, or one its owner named, that delivers it."
    )


def _restated_facts_line(ask: OwnerAsk) -> str:
    if Confirmation(ask).worker_phase != RESTATING_PHASE:
        return ""
    return (
        f"End your result with `{RESTATED_FACTS_KEY}`: under `read`, each merge request, or workspace file or "
        'path:line, you read that decides this ask, as {"kind", "ref"}, and `delivered` true when they show it is '
        "already done. The loop reads each back itself, delivers the ask on a merge request of its ticket or one its "
        "owner named, and starts no other restate until one of them, the ask or its ticket changes.\n"
    )


def _deferral_lines(ask: OwnerAsk) -> str:
    if ask.due_at is None and not ask.condition:
        return ""
    due = f"It was deferred until {ask.due_at:%Y-%m-%d}" if ask.due_at else "It was deferred"
    why = f": {scrub(ask.why_summary)}" if ask.why_summary else ""
    read = f" Its check {ask.condition} last read: {scrub(ask.last_condition_read())}." if ask.condition else ""
    role = f" The role that works it is {ask.role}." if ask.role else ""
    return f"{due}{why}.{read}{role}\n"


def worker_brief(ask: OwnerAsk) -> str:
    linked = f"It is linked to {ask.ticket.issue_url or f'ticket {ask.ticket_id}'}.\n" if ask.ticket else ""
    pointers = _owner_pointers(ask) if ask.is_owner_ask else ""
    rewording = (
        f"Never narrow, defer or reword the ask: propose that with `{ASKS_COMMAND} propose {ask.pk}` and the owner "
        "decides. "
        if ask.is_owner_ask
        else "Never narrow, defer or reword the obligation. "
    )
    return (
        f"ask:{ask.pk} is {ask.state} and needs the next step: {ask.next_step}.\n{linked}"
        f"{_task_lines(ask, Confirmation(ask))}\n{_deferral_lines(ask)}{pointers}{_restated_facts_line(ask)}\n"
        f"Record every step with `{ASKS_COMMAND} evidence {ask.pk} --kind <file|snippet|forge_mr|task|note> "
        f"--ref <reference> --to <next state>`; `delivered` needs a read-back of the artefact. {rewording}"
        f'For the owner\'s input run `{ASKS_COMMAND} need {ask.pk} "<question>?"`: that card is bound to this ask.'
    )


def synthetic_ticket(fragment: str, description: str, *, requested_by: str = "") -> tuple[Ticket, bool]:
    return Ticket.objects.get_or_create(
        issue_url=f"{SYNTHETIC_LOOP_UMBRELLA_URL}#{fragment}",
        defaults={
            "requested_by": requested_by,
            "role": Ticket.Role.AUTHOR,
            "short_description": description[: Ticket.SHORT_DESCRIPTION_MAX_LENGTH],
            "overlay": lambda: Ticket.creation_overlay(FACTORY_OVERLAY),
        },
    )


def task_tree(root: int | None) -> list[int]:
    if root is None:
        return []
    found, frontier = [root], [root]
    for _ in range(_MAX_DEPTH):
        frontier = list(
            Task.objects.filter(parent_task_id__in=frontier)
            .exclude(pk__in=found)
            .order_by("pk")
            .values_list("pk", flat=True)
        )
        if not frontier:
            break
        found.extend(frontier)
    return found


def live_task_of(ask: OwnerAsk, *, now: dt.datetime) -> Task | None:
    """The first task in the ask's own tree someone is working, which the next worker adopts rather than duplicates."""
    tree = task_tree(ask.task_id)
    queued_since = now - dt.timedelta(minutes=stall_after_minutes())
    working = Task.objects.filter(worked_since(queued_since), pk__in=tree, phase=Confirmation(ask).worker_phase)
    live = set(working.values_list("pk", flat=True))
    return next((Task.objects.get(pk=pk) for pk in tree if pk in live), None)


def _start_worker(ask: OwnerAsk) -> Task:
    ticket, _ = synthetic_ticket(f"{ASK_ROW_KIND}={ask.pk}", ask.title or f"Request {ask.pk}")
    return Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket, agent_id=DISPATCHER),
        phase=Confirmation(ask).worker_phase,
        execution_reason=worker_brief(ask),
    )


def filing_subject(message_pk: int) -> str:
    return f"file owner message {message_pk}"


def _filing_fragment(message_pk: int) -> str:
    return f"{FILING_ROW_KIND}={message_pk}"


def filing_workers_of(message_pk: int) -> models.QuerySet[Task]:
    return Task.objects.filter(ticket__issue_url=f"{SYNTHETIC_LOOP_UMBRELLA_URL}#{_filing_fragment(message_pk)}")


def start_filing_worker(message_pk: int, brief: str) -> Task | None:
    if not owner_said_yes_to(OWNER_MESSAGE_FILING):
        return None
    sender = OwnerAskMessage.objects.filter(pk=message_pk).values_list("pending_chat_injection__user_id", flat=True)
    writer = next(iter(sender), "")
    ticket, _ = synthetic_ticket(
        _filing_fragment(message_pk), filing_subject(message_pk), requested_by=f"slack:{writer}" if writer else ""
    )
    return Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket, agent_id=DISPATCHER),
        phase=FILING_PHASE,
        subject=filing_subject(message_pk),
        execution_reason=brief,
    )


class OwnerAskDispatchManager(models.Manager["OwnerAskDispatch"]):
    def enqueue(self, ask: OwnerAsk) -> "OwnerAskDispatch | None":
        with transaction.atomic():
            ask.refresh_from_db(from_queryset=OwnerAsk.objects.select_for_update())
            running = self.filter(ask=ask, outcome=DispatchOutcome.RUNNING).exists()
            if ask.state not in WORKER_STEPS or ask.agent_id or running or Confirmation(ask).is_parked:
                return None
            row, created = self.get_or_create(ask=ask, step=ask.state, generation=ask.generation)
            if not created:
                return None
            adopted = live_task_of(ask, now=timezone.now())
            row.task = adopted or _start_worker(ask)
            row.save(update_fields=["task"])
            OwnerAsk.objects.filter(pk=ask.pk).update(task=row.task)
            observed = "adopted" if adopted else ""
            ask.log(EventKind.DISPATCHED, Actor.LOOP, Evidence(RefKind.TASK, str(row.task_id), observed))
        return row

    def retire_workers(self, ask: OwnerAsk, *, reason: str) -> None:
        dispatches = self.filter(ask=ask)
        roots = set(dispatches.values_list("task_id", flat=True))
        if ask.task is not None:
            roots.add(ask.task.pk)
        chain = {pk for root in roots for pk in task_tree(root)}
        with transaction.atomic():
            active = Task.objects.select_for_update().filter(pk__in=chain, status__in=Task.Status.active())
            for task in active.order_by("pk"):
                record_cancel(task, reason, source="system")
        dispatches.filter(outcome=DispatchOutcome.RUNNING).update(outcome=DispatchOutcome.DONE)

    def settle_finished(self) -> list["OwnerAskDispatch"]:
        finished = self.filter(outcome=DispatchOutcome.RUNNING, task__status__in=Task.Status.terminal())
        return [row for row in finished.select_related("ask") if row.settle()]

    def finished_restates(self) -> list["OwnerAskDispatch"]:
        """Running restate rows whose whole task tree completed; one that handed work on is not finished."""
        completed = self.filter(outcome=DispatchOutcome.RUNNING, task__status=Task.Status.COMPLETED)
        return [
            row
            for row in completed.filter(task__phase=RESTATING_PHASE).select_related("ask", "task")
            if not Task.objects.filter(pk__in=task_tree(row.task_id)).exclude(status=Task.Status.COMPLETED).exists()
        ]


class OwnerAskDispatch(models.Model):
    ask = models.ForeignKey(OwnerAsk, on_delete=models.PROTECT, related_name="dispatches")
    step = models.CharField(max_length=16, choices=AskState)
    generation = models.PositiveIntegerField()
    task = models.ForeignKey(
        "core.Task", null=True, blank=True, on_delete=models.SET_NULL, related_name="owner_ask_dispatches"
    )
    outcome = models.CharField(max_length=16, choices=DispatchOutcome, default=DispatchOutcome.RUNNING)
    facts = models.JSONField(default=dict, db_default={}, blank=True)
    created_at = models.DateTimeField(default=timezone.now)

    objects = OwnerAskDispatchManager()

    class Meta:
        ordering = ("ask_id", "pk")
        verbose_name_plural = "owner ask dispatches"
        constraints = (
            models.UniqueConstraint(
                fields=["ask", "step", "generation"], name="owner_ask_one_worker_per_step_generation"
            ),
        )

    def __str__(self) -> str:
        return f"ask:{self.ask_id} {self.step}@gen{self.generation} {self.outcome}"

    def record_facts(self, facts: RestateFacts) -> None:
        OwnerAskDispatch.objects.filter(pk=self.pk, outcome=DispatchOutcome.RUNNING).update(facts=facts)

    def settle(self) -> bool:
        """Close a finished worker's row; true when it ended with no evidence and the ask was reopened for another.

        A worker that left a reading waiting for the person is done, not lost. A restate whose facts the loop recorded
        and that moved nothing is unchanged: its slot reopens, and the next restate waits for a fact to change. A worker
        that failed on a deterministic halt is not replaced: the next one would fail the same way.
        """
        with transaction.atomic():
            self.ask.refresh_from_db(from_queryset=OwnerAsk.objects.select_for_update())
            moved = self.ask.events.filter(created_at__gte=self.created_at).exclude(kind__in=NOT_PROGRESS).exists()
            waiting = Confirmation(self.ask).is_parked
            no_progress = DispatchOutcome.UNCHANGED if self.facts else DispatchOutcome.WORKER_LOST
            outcome = DispatchOutcome.DONE if moved or waiting else no_progress
            lost = outcome == DispatchOutcome.WORKER_LOST
            running = OwnerAskDispatch.objects.filter(pk=self.pk, outcome=DispatchOutcome.RUNNING)
            if running.update(outcome=outcome) != 1 or moved or waiting:
                return False
            if lost:
                self.ask.log(EventKind.WORKER_LOST, Actor.LOOP, Evidence(RefKind.TASK, str(self.task_id)))
                if self._halted_for_good():
                    return False
            OwnerAsk.objects.filter(pk=self.ask_id).update(generation=models.F("generation") + 1)
        return lost

    def _halted_for_good(self) -> bool:
        can_restate_plan = self.ask.is_owner_ask or (self.task is not None and self.task.phase == BUILD_PHASE)
        return worker_halted_for_good(self.task, can_restate_plan=can_restate_plan)
