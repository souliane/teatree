import datetime as dt
from typing import TYPE_CHECKING

from django.db import IntegrityError, models, transaction
from django.db.models import Count, Exists, F, Max, OuterRef, Q
from django.db.models.functions import Coalesce, Greatest
from django.utils import timezone

from teatree.core.modelkit import gate_registry
from teatree.core.models import Task, Ticket
from teatree.ops.models.owner_ask_errors import DeliveryNotReadyError, OwnerAskError
from teatree.ops.models.owner_ask_filters import WHY_CHARACTERS, OwnerAskEventQuerySet, one_of_edges, worked_since
from teatree.ops.models.owner_ask_text import TITLE_CHARACTERS, bounded_summary, headline
from teatree.ops.models.owner_ask_values import NO_EVIDENCE, Evidence, Obligation, agent_reference
from teatree.ops.models.owner_ask_vocabulary import (
    CLOSING_EVIDENCE_KINDS,
    CLOSING_STATES,
    DELIVERY_READBACK,
    EDGES,
    HELD_OFF_PREFIX,
    NEXT_STEP,
    NOT_PROGRESS,
    OPEN_STATES,
    ORDERED_OFF_PREFIX,
    OWNER_ASKED_STEP,
    OWNER_WORD_KINDS,
    RAISED_BY,
    Actor,
    AskOrigin,
    AskSource,
    AskState,
    EventKind,
    RefKind,
    VersionKind,
    VersionStatus,
)
from teatree.ops.models.owner_proof import OwnerProof
from teatree.owner_asks.owner_ask_pointer import DIGEST_CHARACTERS, SUMMARY_CHARACTERS, digest
from teatree.owner_asks.owner_ask_settings import stall_after_minutes

if TYPE_CHECKING:
    from teatree.ops.models.owner_ask_message import OwnerAskMessage

REQUESTER_CHARACTERS = 128
ORIGIN_KEY_CHARACTERS = 255
ROLE_CHARACTERS = 32
CONDITION_CHARACTERS = 32


class OwnerAskQuerySet(models.QuerySet["OwnerAsk"]):
    def open(self) -> "OwnerAskQuerySet":
        return self.filter(state__in=OPEN_STATES)

    def release_agent(self, ask: "OwnerAsk", agent_id: str) -> "OwnerAskEvent | None":
        with transaction.atomic():
            held = self.open().filter(pk=ask.pk, agent_id=agent_id)
            if held.update(agent_id="", generation=F("generation") + 1) != 1:
                return None
            event = ask.log(EventKind.WORKER_LOST, Actor.AGENT, Evidence(RefKind.NOTE, agent_reference(agent_id)))
        ask.refresh_from_db(fields=["generation", "agent_id"])
        return event

    def with_times_asked(self) -> "OwnerAskQuerySet":
        asked = Q(messages__disposition="filed", messages__disposition_reason="")
        return self.annotate(_times_asked=Count("messages", filter=asked, distinct=True))

    def repeated(self) -> "OwnerAskQuerySet":
        return self.with_times_asked().filter(_times_asked__gte=2)

    def unattended(self, *, now: dt.datetime | None = None) -> "OwnerAskQuerySet":
        queued_since = (now or timezone.now()) - dt.timedelta(minutes=stall_after_minutes())
        candidates = (
            self.repeated()
            .filter(state__in=(AskState.ASKED, AskState.PLANNED), agent_id="")
            .filter(Q(wait_until__isnull=True) | Q(wait_until__lte=now or timezone.now()))
        )
        return candidates.filter(
            pk__in=[ask.pk for ask in candidates if not ask.has_active_work(queued_since=queued_since)]
        )

    def not_yet_due(self, now: dt.datetime) -> "OwnerAskQuerySet":
        return self.filter(due_at__gt=now)

    def workable(self, now: dt.datetime) -> "OwnerAskQuerySet":
        """The open asks a worker can move now: a loop somebody holds off is theirs to switch on, not a worker's."""
        held_off = Q(origin_key__startswith=HELD_OFF_PREFIX) | Q(origin_key__startswith=ORDERED_OFF_PREFIX)
        return self.open().exclude(due_at__gt=now).exclude(held_off)

    def overdue(self, now: dt.datetime) -> "OwnerAskQuerySet":
        return self.open().exclude(origin=AskOrigin.OWNER).filter(due_at__lte=now)

    def stale(self, *, now: dt.datetime, hours: int) -> "OwnerAskQuerySet":
        idle_since = Greatest("last_evidence_at", Coalesce("due_at", "last_evidence_at"))
        return self.workable(now).alias(idle_since=idle_since).filter(idle_since__lt=now - dt.timedelta(hours=hours))

    def stale_and_unflagged(self, *, now: dt.datetime, hours: int) -> "OwnerAskQuerySet":
        flagged_since_evidence = OwnerAskEvent.objects.filter(
            ask=OuterRef("pk"), kind=EventKind.STALE, created_at__gte=OuterRef("last_evidence_at")
        )
        return self.stale(now=now, hours=hours).filter(~Exists(flagged_since_evidence))

    def unverified(self) -> "OwnerAskQuerySet":
        return self.open().filter(Exists(OwnerAskEvent.objects.outstanding_mismatches().filter(ask=OuterRef("pk"))))

    def duplicate_of(self, text_sha256: str, ticket: Ticket | None) -> "OwnerAsk | None":
        """The open ask already standing for the same words on *ticket*: the one intake check every source uses.

        Only work tied to a ticket converges; two ticketless requests with the same words are not proven the same work.
        """
        if ticket is None:
            return None
        standing = self.open().filter(
            ticket=ticket, versions__status=VersionStatus.IN_FORCE, versions__text_sha256=text_sha256
        )
        return standing.order_by("pk").first()

    def flagged_and_unwaiting(self, *, now: dt.datetime) -> "OwnerAskQuerySet":
        return self.open().filter(flagged_at__isnull=False).filter(Q(wait_until__isnull=True) | Q(wait_until__lte=now))

    def create_from_message(
        self, message: "OwnerAskMessage", *, title: str = "", ticket: Ticket | None = None
    ) -> "OwnerAsk":
        with transaction.atomic():
            ask = self.create(
                asker=message.asker, source=message.source, title=title or headline(message.summary), ticket=ticket
            )
            OwnerAskVersion.objects.create(
                ask=ask,
                number=1,
                message=message,
                summary=message.summary,
                text_sha256=message.text_sha256,
                kind=VersionKind.ORIGINAL,
                status=VersionStatus.IN_FORCE,
                author=Actor.OWNER,
            )
        return ask

    def create_obligation(self, obligation: Obligation) -> "OwnerAsk":
        """File what a peer, scanner or duty raised: once per key, kept when merged, never under the owner's name.

        Only ``owner_asks.obligations.raise_obligation`` calls this, after it has checked everything it is given.
        """
        key, words, ticket = obligation.key, obligation.what, obligation.ticket
        merged = self.filter(events__kind=EventKind.ALSO_RAISED, events__observed=key).order_by("pk")
        if (existing := self.filter(origin_key=key).first() or merged.first()) is not None:
            return existing
        if (standing := self.duplicate_of(digest(words), ticket)) is not None:
            standing.note_also_raised(f"also raised by {obligation.origin}:{obligation.requester}", key=key)
            return standing
        due_at = None if obligation.due is None else dt.datetime.combine(obligation.due, dt.time.min, tzinfo=dt.UTC)
        try:
            with transaction.atomic():
                ask = self.create(
                    origin=obligation.origin,
                    requester=obligation.requester,
                    origin_key=key,
                    source=AskSource.OBLIGATION,
                    title=headline(words),
                    ticket=ticket,
                    due_at=due_at,
                    condition=obligation.condition,
                    condition_args=dict(obligation.condition_args),
                    role=obligation.role,
                    why_summary=obligation.why,
                )
                OwnerAskVersion.objects.create(
                    ask=ask,
                    number=1,
                    text=words,
                    text_sha256=digest(words),
                    kind=VersionKind.ORIGINAL,
                    status=VersionStatus.IN_FORCE,
                    author=RAISED_BY[AskOrigin(obligation.origin)],
                )
        except IntegrityError:
            return self.get(origin_key=key)
        return ask


class OwnerAsk(models.Model):
    asker = models.ForeignKey(
        "ops.Operator", null=True, blank=True, on_delete=models.PROTECT, related_name="owner_asks"
    )
    origin = models.CharField(max_length=16, choices=AskOrigin, default=AskOrigin.OWNER)
    requester = models.CharField(max_length=REQUESTER_CHARACTERS, blank=True, default="")
    origin_key = models.CharField(max_length=ORIGIN_KEY_CHARACTERS, blank=True, default="")
    source = models.CharField(max_length=16, choices=AskSource)
    state = models.CharField(max_length=16, choices=AskState, default=AskState.ASKED)
    title = models.CharField(max_length=TITLE_CHARACTERS, blank=True, default="")
    ticket = models.ForeignKey(
        "core.Ticket", null=True, blank=True, on_delete=models.SET_NULL, related_name="owner_asks"
    )
    task = models.ForeignKey("core.Task", null=True, blank=True, on_delete=models.SET_NULL, related_name="owner_asks")
    agent_id = models.CharField(max_length=64, blank=True, default="")
    generation = models.PositiveIntegerField(default=0)
    last_evidence_at = models.DateTimeField(default=timezone.now)
    created_at = models.DateTimeField(default=timezone.now)
    flagged_at = models.DateTimeField(null=True, blank=True)
    wait_until = models.DateTimeField(null=True, blank=True)
    due_at = models.DateTimeField(null=True, blank=True)
    condition = models.CharField(max_length=CONDITION_CHARACTERS, blank=True, default="", db_default="")
    condition_args = models.JSONField(default=dict, db_default={}, blank=True)
    role = models.CharField(max_length=ROLE_CHARACTERS, blank=True, default="", db_default="")
    why_summary = models.CharField(max_length=WHY_CHARACTERS, blank=True, default="", db_default="")

    objects = OwnerAskQuerySet.as_manager()

    class Meta:
        ordering = ("pk",)
        constraints = (
            models.CheckConstraint(
                condition=Q(origin=AskOrigin.OWNER, asker__isnull=False)
                | (~Q(origin=AskOrigin.OWNER) & Q(asker__isnull=True)),
                name="owner_ask_only_an_owner_ask_has_an_asker",
            ),
            models.UniqueConstraint(
                fields=["origin_key"], condition=~Q(origin_key=""), name="owner_ask_origin_key_is_unique"
            ),
            models.CheckConstraint(
                condition=~Q(origin=AskOrigin.OWNER)
                | (Q(due_at__isnull=True) & Q(condition="") & Q(role="") & Q(why_summary="")),
                name="owner_ask_only_an_obligation_carries_a_deferral",
            ),
            models.CheckConstraint(
                condition=Q(condition="") | Q(due_at__isnull=False), name="owner_ask_a_condition_has_a_due_day"
            ),
        )

    def __str__(self) -> str:
        return f"ask:{self.pk} {self.state} {self.title}"

    @property
    def is_owner_ask(self) -> bool:
        return self.origin == AskOrigin.OWNER

    @property
    def raised_by(self) -> str:
        return "the owner" if self.is_owner_ask else f"{self.requester} ({self.origin})"

    @property
    def times_asked(self) -> int:
        if "_times_asked" in self.__dict__:
            return self.__dict__["_times_asked"]
        return self.messages.filter(disposition="filed", disposition_reason="").count()

    def has_active_work(self, *, queued_since: dt.datetime) -> bool:
        worked = worked_since(queued_since)
        running_worker = Task.objects.filter(
            worked, owner_ask_dispatches__ask=self, owner_ask_dispatches__outcome="running"
        ).exists()
        on_its_ticket = Task.objects.filter(worked, ticket_id=self.ticket_id).exists()
        return running_worker or on_its_ticket

    @property
    def worker(self) -> str:
        if self.task_id:
            return f"task:{self.task_id}"
        return agent_reference(self.agent_id) if self.agent_id else ""

    @property
    def next_step(self) -> str:
        proposed = any(version.status == VersionStatus.PROPOSED for version in self.versions.all())
        if proposed:
            return "the owner decides the proposed version"
        if self.state == AskState.DELIVERED and not self.is_owner_ask:
            return "the loop closes it once the artefact reads back unchanged"
        if self.state == AskState.ASKED and self.is_owner_ask:
            return OWNER_ASKED_STEP
        return NEXT_STEP.get(self.state, "")

    def last_condition_read(self) -> str:
        event = self.events.filter(kind=EventKind.CONDITION_READ).order_by("pk").last()
        return event.observed if event is not None else ""

    def in_force_version(self) -> "OwnerAskVersion":
        return self.versions.get(status=VersionStatus.IN_FORCE)

    def require_open(self) -> None:
        if not OwnerAsk.objects.open().filter(pk=self.pk).exists():
            msg = f"ask:{self.pk} is closed, so nothing more is filed, recorded or asked on it: open a new ask for it"
            raise OwnerAskError(msg)

    def log(
        self, kind: str, actor: str, evidence: Evidence = NO_EVIDENCE, *, from_state: str = "", to_state: str = ""
    ) -> "OwnerAskEvent":
        event = OwnerAskEvent.objects.create(
            ask=self,
            kind=kind,
            actor=actor,
            ref_kind=evidence.ref_kind,
            ref=evidence.ref,
            observed=evidence.observed,
            from_state=from_state,
            to_state=to_state,
        )
        if kind not in NOT_PROGRESS:
            OwnerAsk.objects.filter(pk=self.pk).update(last_evidence_at=event.created_at)
            self.last_evidence_at = event.created_at
        return event

    def advance(self, to_state: str, evidence: Evidence, *, actor: str) -> "OwnerAskEvent":
        self._require_reference(evidence, actor=actor)
        if to_state in CLOSING_STATES:
            msg = f"ask:{self.pk} is closed only with the owner's proof: use acknowledge() or withdraw()"
            raise OwnerAskError(msg)
        if to_state == AskState.DELIVERED and evidence.ref_kind == RefKind.FORGE_MR:
            try:
                refusal = gate_registry.get_resolver(DELIVERY_READBACK)
            except KeyError as exc:
                msg = "the owner-ask delivery checker is unavailable"
                raise DeliveryNotReadyError(msg) from exc
            if reason := refusal(self, to_state=to_state, kind=evidence.ref_kind, ref=evidence.ref, now=timezone.now()):
                raise DeliveryNotReadyError(reason)
        return self._move(to_state, evidence, actor=actor)

    def _move(self, to_state: str, evidence: Evidence, *, actor: str) -> "OwnerAskEvent":
        with transaction.atomic():
            event = self.log(EventKind.TRANSITION, actor, evidence, from_state=self.state, to_state=to_state)
            if OwnerAsk.objects.filter(pk=self.pk, state=self.state).update(state=to_state) != 1:
                msg = f"ask:{self.pk} is no longer {self.state}: another process moved it"
                raise OwnerAskError(msg)
        self.state = to_state
        return event

    def record_evidence(self, evidence: Evidence, *, actor: str) -> "OwnerAskEvent":
        self._require_reference(evidence, actor=actor)
        return self.log(EventKind.EVIDENCE, actor, evidence)

    def _require_reference(self, evidence: Evidence, *, actor: str) -> None:
        if not evidence.ref.strip():
            msg = f"ask:{self.pk}: evidence needs a reference to what was done"
            raise OwnerAskError(msg)
        if evidence.ref_kind == RefKind.CONDITION and (actor != Actor.LOOP or self.is_owner_ask):
            msg = f"ask:{self.pk}: a condition read-back is the loop's own, and only on an obligation"
            raise OwnerAskError(msg)

    def acknowledge(self, proof: OwnerProof) -> "OwnerAskEvent":
        if self.state != AskState.DELIVERED:
            msg = f"ask:{self.pk} is {self.state}, and only a delivered ask is acknowledged"
            raise OwnerAskError(msg)
        proof.require(after=self._entered(AskState.DELIVERED))
        return self._move(AskState.ACKNOWLEDGED, Evidence(proof.kind, proof.ref), actor=Actor.OWNER)

    def close_as_delivered(self, read_back: Evidence) -> "OwnerAskEvent":
        """Close a delivered obligation the owner did not raise, on the loop's read-back of its artefact."""
        if self.is_owner_ask:
            msg = f"ask:{self.pk} is the owner's, so it is closed only with their proof: use acknowledge()"
            raise OwnerAskError(msg)
        if self.state != AskState.DELIVERED:
            msg = f"ask:{self.pk} is {self.state}, and only a delivered obligation is closed"
            raise OwnerAskError(msg)
        if read_back.ref_kind not in CLOSING_EVIDENCE_KINDS or not read_back.observed:
            msg = f"ask:{self.pk}: an obligation closes on a read-back of its artefact"
            raise OwnerAskError(msg)
        return self._move(AskState.ACKNOWLEDGED, read_back, actor=Actor.LOOP)

    def withdraw(self, proof: OwnerProof) -> "OwnerAskEvent":
        self.require_open()
        proof.require(after=self.created_at)
        return self._move(AskState.WITHDRAWN, Evidence(proof.kind, proof.ref), actor=Actor.OWNER)

    def requeue_as_stale(self, *, now: dt.datetime, hours: int) -> "OwnerAskEvent | None":
        with transaction.atomic():
            if not OwnerAsk.objects.stale_and_unflagged(now=now, hours=hours).filter(pk=self.pk).exists():
                return None
            flag = self.log(EventKind.STALE, Actor.LOOP, Evidence(RefKind.NOTE, "stale", f"no evidence for {hours}h"))
            OwnerAsk.objects.filter(pk=self.pk).update(generation=F("generation") + 1, agent_id="")
        self.refresh_from_db(fields=["generation", "agent_id"])
        return flag

    def last_activity_at(self) -> dt.datetime:
        """When real work last moved the ask: a bare free-text note is no activity."""
        progress = self.events.exclude(kind__in=NOT_PROGRESS).exclude(kind=EventKind.EVIDENCE, ref_kind=RefKind.NOTE)
        return progress.aggregate(at=Max("created_at"))["at"] or self.created_at

    def requeue_as_stalled(self, *, since: dt.datetime) -> "OwnerAskEvent | None":
        with transaction.atomic():
            if self.events.filter(kind=EventKind.STALLED, created_at__gte=since).exists():
                return None
            flag = self.log(EventKind.STALLED, Actor.LOOP, Evidence(RefKind.NOTE, "stalled", "no active work"))
            OwnerAsk.objects.filter(pk=self.pk).update(generation=F("generation") + 1, agent_id="")
        self.refresh_from_db(fields=["generation", "agent_id"])
        return flag

    def flag(self, proof: OwnerProof) -> "OwnerAskEvent":
        with transaction.atomic():
            self.require_open()
            proof.require(after=self.created_at)
            if OwnerAsk.objects.filter(pk=self.pk, flagged_at__isnull=True).update(flagged_at=proof.at) != 1:
                msg = f"ask:{self.pk} is already flagged"
                raise OwnerAskError(msg)
            return self.log(EventKind.FLAGGED, Actor.OWNER, Evidence(proof.kind, proof.ref))

    def accept_wait(self, proof: OwnerProof, *, until: dt.date) -> "OwnerAskEvent":
        ends_at = dt.datetime.combine(until, dt.time.max, tzinfo=dt.UTC)
        if ends_at <= timezone.now():
            msg = f"ask:{self.pk}: a wait ends in the future, and {until} is past"
            raise OwnerAskError(msg)
        with transaction.atomic():
            self.require_open()
            proof.require(after=self.created_at)
            if self.events.filter(kind=EventKind.WAIT_ACCEPTED, ref=proof.ref).exists():
                msg = f"ask:{self.pk}: that owner message already set a wait, so replaying it changes nothing"
                raise OwnerAskError(msg)
            OwnerAsk.objects.filter(pk=self.pk).update(wait_until=ends_at)
            return self.log(
                EventKind.WAIT_ACCEPTED, Actor.OWNER, Evidence(proof.kind, proof.ref, f"until {until.isoformat()}")
            )

    def note_also_raised(self, ref: str, *, key: str) -> None:
        if not self.events.filter(kind=EventKind.ALSO_RAISED, observed=key).exists():
            self.log(EventKind.ALSO_RAISED, Actor.LOOP, Evidence(RefKind.NOTE, ref, key))

    def link_ticket(self, ticket: Ticket) -> bool:
        return OwnerAsk.objects.open().filter(pk=self.pk, ticket__isnull=True).update(ticket=ticket) == 1

    def link_agent(self, agent_id: str) -> "OwnerAskEvent":
        with transaction.atomic():
            self.require_open()
            OwnerAsk.objects.filter(pk=self.pk).update(agent_id=agent_id)
            event = self.log(EventKind.DISPATCHED, Actor.AGENT, Evidence(RefKind.NOTE, agent_reference(agent_id)))
        self.agent_id = agent_id
        return event

    def propose_version(self, kind: str, words: str, *, author: str, summary: str = "") -> "OwnerAskVersion":
        if not words.strip():
            msg = f"ask:{self.pk}: a blank proposal changes nothing"
            raise OwnerAskError(msg)
        with transaction.atomic():
            self.require_open()
            latest = self.versions.aggregate(latest=Max("number"))["latest"]
            version = OwnerAskVersion.objects.create(
                ask=self,
                number=latest + 1,
                text=words,
                summary=bounded_summary(summary),
                text_sha256=digest(words),
                kind=kind,
                status=VersionStatus.PROPOSED,
                author=author,
            )
            self.log(EventKind.VERSION_PROPOSED, author, Evidence(RefKind.NOTE, f"v{version.number}"))
        return version

    def _entered(self, state: str) -> dt.datetime | None:
        transition = self.events.filter(kind=EventKind.TRANSITION, to_state=state).values_list("created_at", flat=True)
        return transition.first()


class OwnerAskVersion(models.Model):
    ask = models.ForeignKey(OwnerAsk, on_delete=models.PROTECT, related_name="versions")
    number = models.PositiveIntegerField()
    text = models.TextField(blank=True, default="")
    summary = models.CharField(max_length=SUMMARY_CHARACTERS, blank=True, default="")
    message = models.ForeignKey(
        "ops.OwnerAskMessage", null=True, blank=True, on_delete=models.PROTECT, related_name="versions"
    )
    text_sha256 = models.CharField(max_length=DIGEST_CHARACTERS)
    kind = models.CharField(max_length=16, choices=VersionKind)
    status = models.CharField(max_length=16, choices=VersionStatus)
    author = models.CharField(max_length=16, choices=Actor)
    accepted_proof_ref = models.CharField(max_length=255, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        ordering = ("ask_id", "number")
        constraints = (
            models.UniqueConstraint(fields=["ask", "number"], name="owner_ask_version_number_is_unique"),
            models.UniqueConstraint(
                fields=["ask"],
                condition=Q(status=VersionStatus.IN_FORCE),
                name="owner_ask_has_one_version_in_force",
            ),
            models.CheckConstraint(
                condition=~Q(status=VersionStatus.IN_FORCE)
                | Q(author=Actor.OWNER)
                | ~Q(accepted_proof_ref="")
                | Q(kind=VersionKind.ORIGINAL, number=1),
                name="owner_ask_agent_version_in_force_needs_the_owners_word",
            ),
            models.CheckConstraint(
                condition=~Q(author=Actor.OWNER) | Q(text=""), name="owner_ask_owner_version_holds_no_words"
            ),
        )

    def __str__(self) -> str:
        return f"ask:{self.ask_id} v{self.number} {self.status}"

    @property
    def statement(self) -> str:
        return self.summary or self.text

    def accept(self, proof: OwnerProof, *, observed: str = "") -> None:
        proof.require(after=self.created_at)
        with transaction.atomic():
            self.ask.require_open()
            OwnerAskVersion.objects.filter(ask=self.ask, status=VersionStatus.IN_FORCE).update(
                status=VersionStatus.SUPERSEDED
            )
            proposed = OwnerAskVersion.objects.filter(pk=self.pk, status=VersionStatus.PROPOSED)
            if proposed.update(status=VersionStatus.IN_FORCE, accepted_proof_ref=f"{proof.kind}:{proof.ref}") != 1:
                msg = f"{self} is not proposed any more"
                raise OwnerAskError(msg)
            self.ask.log(EventKind.VERSION_ACCEPTED, Actor.OWNER, Evidence(proof.kind, proof.ref, observed))
        self.refresh_from_db()

    def decline(self, proof: OwnerProof) -> None:
        proof.require(after=self.created_at)
        with transaction.atomic():
            self.ask.require_open()
            proposed = OwnerAskVersion.objects.filter(pk=self.pk, status=VersionStatus.PROPOSED)
            if proposed.update(status=VersionStatus.SUPERSEDED) != 1:
                msg = f"{self} is not proposed any more"
                raise OwnerAskError(msg)
            self.ask.log(EventKind.VERSION_DECLINED, Actor.OWNER, Evidence(proof.kind, proof.ref, f"v{self.number}"))
        self.refresh_from_db()


class OwnerAskEvent(models.Model):
    ask = models.ForeignKey(OwnerAsk, on_delete=models.PROTECT, related_name="events")
    kind = models.CharField(max_length=24, choices=EventKind)
    from_state = models.CharField(max_length=16, blank=True, default="")
    to_state = models.CharField(max_length=16, blank=True, default="")
    ref_kind = models.CharField(max_length=16, choices=RefKind, blank=True, default="")
    ref = models.CharField(max_length=1024, blank=True, default="")
    observed = models.TextField(blank=True, default="")
    actor = models.CharField(max_length=16, choices=Actor)
    created_at = models.DateTimeField(default=timezone.now)

    objects = OwnerAskEventQuerySet.as_manager()

    class Meta:
        ordering = ("ask_id", "pk")
        constraints = (
            models.CheckConstraint(
                condition=~Q(kind=EventKind.TRANSITION) | one_of_edges(*EDGES),
                name="owner_ask_transition_is_an_allowed_edge",
            ),
            models.CheckConstraint(
                condition=~Q(kind=EventKind.TRANSITION, to_state=AskState.DELIVERED)
                | (Q(ref_kind__in=CLOSING_EVIDENCE_KINDS) & ~Q(observed="")),
                name="owner_ask_delivered_needs_a_read_back",
            ),
            models.CheckConstraint(
                condition=~Q(kind=EventKind.TRANSITION, to_state__in=CLOSING_STATES)
                | (Q(actor=Actor.OWNER) & Q(ref_kind__in=OWNER_WORD_KINDS))
                | (
                    Q(to_state=AskState.ACKNOWLEDGED, actor=Actor.LOOP, ref_kind__in=CLOSING_EVIDENCE_KINDS)
                    & ~Q(observed="")
                ),
                name="owner_ask_only_the_owner_closes_an_ask",
            ),
        )

    def __str__(self) -> str:
        return f"ask:{self.ask_id} {self.kind} {self.from_state}>{self.to_state}"
