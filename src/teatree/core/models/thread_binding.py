import hashlib
import json
from datetime import timedelta
from typing import TYPE_CHECKING, ClassVar, cast

from django.apps import apps
from django.db import models, transaction
from django.db.models import F, Q
from django.utils import timezone

from teatree.core.modelkit.phases import COORDINATING_PHASE, PhaseCost, phase_cost
from teatree.core.models.errors import LeaseLostError
from teatree.core.models.task_claim_identity import claim_generation, locked_run_task
from teatree.utils.command_digest import command_digest, direction_with_id
from teatree.utils.standing_conversation import STANDING_CONVERSATION_PREFIX

if TYPE_CHECKING:
    from teatree.core.models.pending_chat_injection import PendingChatInjection
    from teatree.core.models.task import Task
    from teatree.core.models.ticket import Ticket


class AnswerFate(models.TextChoices):
    """How a turn's answer left, and so why its turn ended; ``LOST`` alone leaves the turn open to replay."""

    POSTED = "posted"
    CARDED = "carded"
    NO_THREAD = "no_thread"
    NO_ANSWER = "no_answer"
    UNREADABLE = "unreadable"
    STOPPED = "stopped"
    LOST = "lost"


def slack_command_id(overlay: str, channel: str, slack_ts: str) -> str:
    payload = json.dumps([overlay, channel, slack_ts], ensure_ascii=False, separators=(",", ":"))
    return f"slack:{hashlib.sha256(payload.encode()).hexdigest()}"


def _recorded_in_thread(channel: str, thread_ts: str) -> Q:
    """Tasks whose own Slack origin names *channel*, and *thread_ts* when one is given."""
    in_channel = Q(slack_origin__channel=channel)
    return in_channel & Q(slack_origin__slack_ts=thread_ts) if thread_ts else in_channel


class ThreadBinding(models.Model):
    ticket_id: int
    overlay = models.CharField(max_length=64, blank=True, default="")
    channel = models.CharField(max_length=64)
    thread_ts = models.CharField(max_length=64)
    ticket = models.ForeignKey("core.Ticket", on_delete=models.CASCADE, related_name="slack_threads")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "teatree_thread_binding"
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["overlay", "channel", "thread_ts"], name="uniq_thread_binding_origin")
        ]

    def __str__(self) -> str:
        return f"{self.overlay}:{self.channel}:{self.thread_ts} -> ticket {self.ticket_id}"

    @classmethod
    def bind(cls, *, ticket: "Ticket", channel: str, thread_ts: str) -> "ThreadBinding":
        if not channel or not thread_ts:
            msg = "A Slack thread binding needs channel and root timestamp"
            raise ValueError(msg)
        binding, _created = cls.objects.get_or_create(
            overlay=ticket.overlay, channel=channel, thread_ts=thread_ts, defaults={"ticket": ticket}
        )
        if binding.ticket_id != ticket.pk:
            msg = "A Slack thread is already bound to another ticket"
            raise ValueError(msg)
        return binding

    def tasks(self) -> "models.QuerySet[Task]":
        """The tasks of THIS thread: on the standing conversation row only those its messages started."""
        return ThreadBinding.bound_tasks(overlay=self.overlay, channel=self.channel, thread_ts=self.thread_ts)

    @staticmethod
    def bound_tasks(*, overlay: str, channel: str, thread_ts: str = "") -> "models.QuerySet[Task]":
        """The tasks of the tickets bound to one thread, or to every thread of *channel* when *thread_ts* is blank.

        A ticket of its own (a work ticket, an older per-thread conversation row) is the thread's: all its tasks
        belong to it. The standing row hosts every thread, so there a task belongs only to the thread recorded on
        it — never to a neighbour that happens to share the row.
        """
        from teatree.core.models.task import Task

        bindings = ThreadBinding.objects.filter(overlay=overlay, channel=channel)
        if thread_ts:
            bindings = bindings.filter(thread_ts=thread_ts)
        standing = Q(ticket__issue_url__startswith=STANDING_CONVERSATION_PREFIX)
        return Task.objects.filter(ticket__in=bindings.values("ticket")).filter(
            ~standing | _recorded_in_thread(channel, thread_ts)
        )

    @staticmethod
    def conversation_coordinators(*, overlay: str, channel: str, thread_root: str = "") -> "models.QuerySet[Task]":
        """The coordinator tasks of the conversation a message continues: by their own Slack origin or their binding.

        A reply in a thread continues that thread's conversation; a top-level message continues the channel's latest
        one, so it takes them all. The origin finds a coordinator hosted on the standing row for a work ticket's
        thread; the binding finds one on a conversation row of its own.
        """
        bound = ThreadBinding.bound_tasks(overlay=overlay, channel=channel, thread_ts=thread_root).values("pk")
        return apps.get_model("core", "Task").objects.filter(
            Q(pk__in=bound) | _recorded_in_thread(channel, thread_root),
            phase=COORDINATING_PHASE,
            ticket__overlay=overlay,
        )

    @staticmethod
    def of_task(task: "Task") -> "models.QuerySet[ThreadBinding]":
        """The bindings that follow *task*'s conversation: its own thread on the standing row, else its ticket's."""
        bindings = ThreadBinding.objects.filter(ticket_id=task.ticket_id)
        if not task.ticket.is_standing_conversation():
            return bindings
        origin = task.slack_answer_context()
        return bindings.filter(channel=str(origin.get("channel") or ""), thread_ts=str(origin.get("slack_ts") or ""))


class DirectionMismatchError(ValueError):
    """The command identity already belongs to a different delivery."""


class NoReplayOriginError(ValueError):
    """A queued conversation turn has no address to resume it at."""


class SessionCommand(models.Model):
    ticket_id: int
    task_id: int

    TAKEN_BY_LIVE_SESSION: ClassVar[frozenset[str]] = frozenset({"accepted_current_turn", "accepted_new_turn"})
    """A running session took the message into its current turn or as a new turn."""

    SENDING_NEXT_TURN: ClassVar[str] = "sending_next_turn"
    UNKNOWN_DELIVERY: ClassVar[str] = "unknown_delivery"
    STALE_COMMAND: ClassVar[str] = "stale_command"
    REJECTED: ClassVar[str] = "rejected"
    UNSETTLED_DELIVERY: ClassVar[frozenset[str]] = frozenset({"", SENDING_NEXT_TURN, UNKNOWN_DELIVERY})
    QUEUED_FOR_NEXT_TURN: ClassVar[str] = "accepted_next_turn"
    """A busy session holds the message as its next turn; it becomes ``accepted_new_turn`` when that turn starts."""

    HANDED_TO_LIVE_SESSION: ClassVar[frozenset[str]] = TAKEN_BY_LIVE_SESSION | {QUEUED_FOR_NEXT_TURN}

    TAKEN_IN_PLACE: ClassVar[frozenset[str]] = TAKEN_BY_LIVE_SESSION | {"queued"}
    """The words a run took on top of its own start: taken into a live turn, or queued for its next run's brief.

    These are the operator inputs a run records, and the answers a parked run applies.
    """

    REACHED_THE_RUN: ClassVar[frozenset[str]] = TAKEN_IN_PLACE | {"queued_followup", "queued_resume", "answered_resume"}
    """Every outcome after which the message's words are in the task's hands: the run was started from it
    (``queued_followup``), a live session took it, it waits for the next run, or the task resumes with it
    (``queued_resume``, and ``answered_resume`` for an answer to the card the task parked on). A rejected,
    unconfirmed, unmatched or still unsettled delivery is not among them.
    """
    command_id = models.CharField(max_length=128, unique=True)
    ticket = models.ForeignKey("core.Ticket", on_delete=models.CASCADE, related_name="session_commands")
    task = models.ForeignKey("core.Task", on_delete=models.CASCADE, related_name="session_commands")
    text = models.TextField()
    delivery_digest = models.CharField(max_length=64, blank=True, db_default="", default="")
    delivery_reserved = models.BooleanField(db_default=False, default=False)
    reservation_claim = models.TextField(blank=True, db_default="", default="")
    requester_identity = models.CharField(max_length=160, blank=True, db_default="", default="")
    instruction_only = models.BooleanField(db_default=False, default=False)
    answer_channel = models.CharField(max_length=64, blank=True, default="")
    answer_thread_ts = models.CharField(max_length=64, blank=True, default="")
    outcome = models.CharField(max_length=40, blank=True, default="")
    code = models.CharField(max_length=40, blank=True, default="")
    accepted_at = models.CharField(max_length=64, blank=True, default="")
    created_at = models.DateTimeField(auto_now_add=True)
    turn_ended_at = models.DateTimeField(null=True, blank=True)
    answer_fate = models.CharField(max_length=16, choices=AnswerFate, blank=True, default="")
    replayed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "teatree_session_command"

    def __str__(self) -> str:
        return f"{self.command_id}: {self.outcome or 'unsettled'}"

    _taken_before_claim: ClassVar[Q] = Q(task__claimed_at__gt=F("created_at"))
    """``created_at`` is when a session took the command, so a claim after it means the run that took it is gone."""

    _reserved_unsettled: ClassVar[Q] = Q(delivery_reserved=True, outcome__in=UNSETTLED_DELIVERY)
    _unconfirmed: ClassVar[Q] = Q(outcome=UNKNOWN_DELIVERY) | _reserved_unsettled
    _awaiting_worker: ClassVar[Q] = Q(delivery_reserved=False, outcome__in=UNSETTLED_DELIVERY)
    _interrupted_refusal: ClassVar[Q] = Q(replayed_at__isnull=False, outcome=REJECTED)
    _legacy_slack_origin: ClassVar[Q] = Q(command_id__startswith="slack:", answer_channel__gt="")
    _live_delivery: ClassVar[Q] = (
        Q(outcome__in=HANDED_TO_LIVE_SESSION)
        | _unconfirmed
        | (_awaiting_worker & Q(instruction_only=False) & (Q(delivery_digest__gt="") | _legacy_slack_origin))
        | _interrupted_refusal
    )

    @classmethod
    def unconfirmed_deliveries(cls) -> "models.QuerySet[SessionCommand]":
        return cls.objects.filter(cls._unconfirmed)

    @classmethod
    def message_of(cls, command_id: str, *, thread: tuple[str, str] = ("", "")) -> "PendingChatInjection | None":
        if not command_id.startswith("slack:"):
            return None
        injections = cast("type[PendingChatInjection]", apps.get_model("core", "PendingChatInjection"))
        channel, root = thread
        candidates = Q(received_at__gte=timezone.now() - timedelta(days=1))
        if channel and root:
            candidates |= Q(channel=channel) & (Q(slack_ts=root) | Q(thread_ts=root))
        return next(
            (
                row
                for row in injections.objects.filter(candidates).order_by("-pk").iterator()
                if slack_command_id(row.overlay, row.channel, row.slack_ts) == command_id
            ),
            None,
        )

    @classmethod
    def latest_live_turn(cls, task: "Task") -> "SessionCommand | None":
        taken = cls.objects.filter(task=task, outcome__in=cls.TAKEN_BY_LIVE_SESSION, instruction_only=False).order_by(
            "-pk"
        )
        return taken.filter(turn_ended_at__isnull=True).exclude(answer_fate=AnswerFate.LOST).first() or taken.first()

    @classmethod
    def _open_turns(cls) -> "models.QuerySet[SessionCommand]":
        return cls.objects.filter(outcome__in={*cls.REACHED_THE_RUN, ""}, turn_ended_at__isnull=True)

    @classmethod
    def of_the_ending_turn(cls, task: "Task", command_id: str = "") -> list[int]:
        """The commands *task*'s ending turn held, a steer still being sent among them, and the one that started it.

        Read before the turn's answer is posted, so a later arrival is not one. A command taken before the task's
        current claim was held by a run that is gone: its turn is not this one. A first turn, which names no command,
        was started by the task's own message, so that message's command ends with it.
        """
        held = cls._open_turns().filter(task=task).exclude(answer_fate=AnswerFate.LOST).exclude(cls._taken_before_claim)
        started_by = command_id or cls._origin_command_id(task)
        started = (
            cls.objects.filter(task=task, command_id=started_by, turn_ended_at__isnull=True) if started_by else None
        )
        return list((held if started is None else held | started).values_list("pk", flat=True))

    @staticmethod
    def _origin_command_id(task: "Task") -> str:
        origin = task.slack_answer_context()
        channel, slack_ts = str(origin.get("channel") or ""), str(origin.get("slack_ts") or "")
        return slack_command_id(task.ticket.overlay, channel, slack_ts) if channel and slack_ts else ""

    @classmethod
    def end_turn(cls, commands: list[int], fate: AnswerFate = AnswerFate.POSTED) -> None:
        cls.objects.filter(pk__in=commands, turn_ended_at__isnull=True).update(
            turn_ended_at=timezone.now(), answer_fate=fate
        )

    @classmethod
    def lose_answer(cls, commands: list[int]) -> None:
        """*commands* stay open to replay: their turn ended without its answer leaving, and no later turn ends them."""
        cls.objects.filter(pk__in=commands).update(answer_fate=AnswerFate.LOST)

    @classmethod
    def end_the_open_turns_of(cls, tasks: "models.QuerySet[Task]") -> None:
        """A stop ends every open turn of *tasks*, queued next turns included, so none is replayed."""
        live = cls.objects.filter(cls._live_delivery, turn_ended_at__isnull=True)
        cls.end_turn(
            list((cls._open_turns() | live).filter(task__in=tasks).values_list("pk", flat=True)), AnswerFate.STOPPED
        )

    @classmethod
    def lost_turns(cls, tasks: "models.QuerySet[Task]") -> "models.QuerySet[SessionCommand]":
        """Live turns from departed runs that have yet to reach a replacement worker."""
        claimed = cast("type[Task]", apps.get_model("core", "Task")).Status.CLAIMED
        run_gone = ~Q(task__status=claimed) | cls._taken_before_claim
        return cls.objects.filter(
            run_gone & cls._live_delivery,
            Q(replayed_at__isnull=True) | cls._awaiting_worker | cls._interrupted_refusal,
            task__in=tasks,
            instruction_only=False,
            turn_ended_at__isnull=True,
        ).order_by("pk")

    @staticmethod
    def _keeps_live_words(task: "Task") -> bool:
        """An answering task answers each message in its thread and replays a lost one, so it is never re-briefed."""
        return phase_cost(task.phase) is not PhaseCost.ANSWERING

    @classmethod
    def _direction_row(cls, task: "Task", text: str, command_id: str) -> "SessionCommand":
        row, _ = cls.objects.select_for_update().get_or_create(  # select-for-update: caller-atomic
            command_id=command_id,
            defaults={"ticket_id": task.ticket_id, "task_id": task.pk, "text": text, "instruction_only": True},
        )
        if row.task_id != task.pk or row.ticket_id != task.ticket_id:
            raise DirectionMismatchError
        return row

    def matches_delivery(self, text: str, kind: str) -> bool:
        if not self.delivery_digest:
            return self.text == text
        if self.delivery_digest == command_digest(text, kind):
            return True
        return (
            kind == "follow_up"
            and not self.delivery_reserved
            and self.delivery_digest == command_digest(text, "steer")
            and self.has_replay_origin()
        )

    @classmethod
    @transaction.atomic
    def reserve(cls, task: "Task", text: str, command_id: str, kind: str, *, queued: bool) -> str | None:
        if locked_run_task(task, allow_unclaimed=True) is None:
            return cls.STALE_COMMAND
        row = cls._direction_row(task, text, command_id)
        if row.answer_fate == AnswerFate.STOPPED:
            return cls.STALE_COMMAND
        if not row.matches_delivery(text, kind):
            raise DirectionMismatchError
        if queued and not cls._keeps_live_words(task) and not row.has_replay_origin():
            raise NoReplayOriginError
        if row.delivery_reserved or row.outcome not in {"", cls.SENDING_NEXT_TURN}:
            return row.outcome if row.outcome in cls.HANDED_TO_LIVE_SESSION else cls.UNKNOWN_DELIVERY
        row.requester_identity = row.verified_requester()
        row.delivery_digest = command_digest(text, kind)
        row.delivery_reserved = True
        row.reservation_claim = claim_generation(task)
        row.created_at = timezone.now()
        row.save(
            update_fields=[
                "created_at",
                "delivery_digest",
                "delivery_reserved",
                "requester_identity",
                "reservation_claim",
            ]
        )
        return None

    def verified_requester(self) -> str:
        if self.instruction_only:
            return ""
        if self.requester_identity:
            return self.requester_identity
        message = type(self).message_of(self.command_id)
        return f"slack:{message.user_id}" if message is not None and message.user_id else ""

    def has_replay_origin(self) -> bool:
        return not self.instruction_only and bool(self.answer_channel or type(self).message_of(self.command_id))

    @classmethod
    @transaction.atomic
    def keep(cls, task: "Task", text: str, *, command_id: str, outcome: str) -> None:
        if locked_run_task(task, allow_unclaimed=True) is not None:
            row = cls._direction_row(task, text, command_id)
        elif generation := claim_generation(task):
            row = (
                cls.objects.select_for_update()
                .filter(task=task, command_id=command_id, delivery_reserved=True, reservation_claim=generation)
                .first()
            )
        else:
            row = None
        if row is None:
            msg = f"Task {task.pk} moved on before direction {command_id} settled"
            raise LeaseLostError(msg)
        if not any(row.matches_delivery(text, kind) for kind in ("steer", "follow_up")):
            raise DirectionMismatchError
        if outcome == cls.QUEUED_FOR_NEXT_TURN and not cls._keeps_live_words(task) and not row.has_replay_origin():
            raise NoReplayOriginError
        if row.outcome in cls.HANDED_TO_LIVE_SESSION:
            return
        row.outcome = outcome
        row.save(update_fields=["outcome"])

    @classmethod
    def words_for_the_next_run(cls, task: "Task") -> list[str]:
        """What *task*'s next run is briefed with: the words queued for it and, for a work task, its runs took."""
        words = Q(outcome="queued")
        if cls._keeps_live_words(task):
            accepted = Q(outcome__in=cls.HANDED_TO_LIVE_SESSION)
            words |= accepted & Q(turn_ended_at__isnull=True, replayed_at__isnull=True)
        return [
            direction_with_id(text, key)
            for key, text in cls.objects.filter(words, task=task).order_by("pk").values_list("command_id", "text")
        ]

    @classmethod
    def unsettled_work_directions(cls, task: "Task") -> "models.QuerySet[SessionCommand]":
        rows = cls.objects.filter(cls._reserved_unsettled, task=task, turn_ended_at__isnull=True)
        return rows.exclude(reservation_claim="") if cls._keeps_live_words(task) else rows.none()

    def delivery_rows(self) -> "models.QuerySet[SessionCommand]":
        return type(self).objects.filter(pk=self.pk, task_id=self.task_id, replayed_at=self.replayed_at)

    def record_sender_receipt(
        self, expected: str, outcome: str, *, code: str = "", accepted_at: str = ""
    ) -> "SessionCommand | None":
        # A worker can settle the command, or start its queued turn, before the sender receives its reply.
        delivery = self.delivery_rows().exclude(answer_fate=AnswerFate.STOPPED)
        delivery.filter(outcome__in={expected, outcome}).update(outcome=outcome, code=code, accepted_at=accepted_at)
        return delivery.first()

    @classmethod
    def start_next_turn(cls, task_pk: int, command_id: str) -> None:
        cls.objects.filter(
            task_id=task_pk,
            command_id=command_id,
            outcome__in={"", cls.SENDING_NEXT_TURN, cls.QUEUED_FOR_NEXT_TURN},
            turn_ended_at__isnull=True,
        ).update(outcome="accepted_new_turn")

    @classmethod
    def confirmed_delivery(cls) -> Q:
        # Legacy queued rows can hold only a send claim until the runner starts or returns a receipt.
        unconfirmed = Q(outcome=cls.QUEUED_FOR_NEXT_TURN, accepted_at="")
        return Q(outcome__in=cls.REACHED_THE_RUN | cls.HANDED_TO_LIVE_SESSION) & ~unconfirmed

    def is_in_the_open_turn_of(self, task: "Task") -> bool:
        """Whether sending this command to *task* again would repeat it: *task* has it in a turn that is still open."""
        return (
            type(self)
            .objects.filter(
                self.confirmed_delivery(),
                pk=self.pk,
                outcome__in=self.HANDED_TO_LIVE_SESSION,
                turn_ended_at__isnull=True,
                task_id=task.pk,
            )
            .exists()
        )

    def _open_delivery_snapshot(self) -> "models.QuerySet[SessionCommand]":
        return self.delivery_rows().filter(
            created_at=self.created_at,
            outcome=self.outcome,
            delivery_reserved=self.delivery_reserved,
            turn_ended_at__isnull=True,
        )

    def prepare_replay(self, task: "Task", *, digest: str, outcome: str) -> "SessionCommand | None":
        now = timezone.now()
        if not self._open_delivery_snapshot().update(
            replayed_at=now,
            task_id=task.pk,
            ticket_id=task.ticket_id,
            outcome=outcome,
            code="",
            accepted_at="",
            created_at=now,
            delivery_digest=digest,
            delivery_reserved=False,
            reservation_claim="",
            answer_fate="",
        ):
            return None
        return (
            type(self).objects.filter(pk=self.pk, task_id=task.pk, replayed_at=now, turn_ended_at__isnull=True).first()
        )

    def settle_refused_send(self, expected: str, previous: "SessionCommand | None", *, offline: bool = False) -> bool:
        current = self.delivery_rows().filter(turn_ended_at__isnull=True)
        if offline:
            current = current.filter(outcome=expected, delivery_reserved=False, created_at=self.created_at)
        else:
            current = current.filter(outcome__in={expected, self.REJECTED})
        if previous is None:
            return bool(current.delete()[0])
        return bool(
            current.update(
                replayed_at=previous.replayed_at,
                task_id=previous.task_id,
                ticket_id=previous.ticket_id,
                outcome=previous.outcome,
                code=previous.code,
                accepted_at=previous.accepted_at,
                created_at=previous.created_at,
                delivery_digest=previous.delivery_digest,
                delivery_reserved=previous.delivery_reserved,
                reservation_claim=previous.reservation_claim,
                answer_fate=previous.answer_fate,
            )
        )
