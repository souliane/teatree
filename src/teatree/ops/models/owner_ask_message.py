import datetime as dt
import logging
from dataclasses import dataclass, field
from typing import TypedDict

from django.db import models, transaction
from django.db.migrations.recorder import MigrationRecorder
from django.db.models import Q
from django.db.models.signals import post_save
from django.dispatch import receiver
from django.utils import timezone

from teatree.core.forge_url import MESSAGE_ROW_KIND
from teatree.core.models import Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.pending_chat_injection import PendingChatInjection
from teatree.core.models.ticket_start_record import LoopRowKind, register_loop_row_kind
from teatree.ops.models.operator import Operator
from teatree.ops.models.owner_ask import OwnerAsk, OwnerAskError, bounded_summary
from teatree.ops.models.owner_ask_vocabulary import AskOrigin, AskSource
from teatree.owner_asks.owner_ask_pointer import (
    DIGEST_CHARACTERS,
    SUMMARY_CHARACTERS,
    Fingerprint,
    digest,
    fingerprint_of,
)

logger = logging.getLogger(__name__)

# The app's start migration; when it ran is when this box began holding owner asks (a carry keeps the old date).
INSTALL_MIGRATION = "0001_postgres_start"
_CAPTURE_ONLY = Q(source=AskSource.MAC_TRANSCRIPT)


def installed_at() -> dt.datetime | None:
    return (
        MigrationRecorder.Migration.objects.filter(app="ops", name=INSTALL_MIGRATION)
        .values_list("applied", flat=True)
        .first()
    )


class Disposition(models.TextChoices):
    UNFILED = "unfiled"
    FILED = "filed"
    CARD_ANSWER = "card_answer"
    NOT_AN_ASK = "not_an_ask"


class Provenance(TypedDict, total=False):
    transcript_path: str
    uuid: str
    start: int
    end: int
    session_id: str


@dataclass(frozen=True, slots=True)
class Origin:
    captured_at: dt.datetime | None = None
    injection: PendingChatInjection | None = None
    provenance: Provenance = field(default_factory=Provenance)
    source_ref: str = ""
    summary: str = ""


class OwnerAskMessageManager(models.Manager["OwnerAskMessage"]):
    def capture(
        self,
        *,
        fingerprint: Fingerprint,
        source: str,
        durable_key: str,
        asker: Operator,
        origin: "Origin | None" = None,
    ) -> "OwnerAskMessage":
        origin = origin or Origin()
        message, _ = self.get_or_create(
            durable_key=durable_key,
            defaults={
                "text_sha256": fingerprint.text_sha256,
                "shingle_digests": list(fingerprint.shingle_digests),
                "source_ref": origin.source_ref or durable_key,
                "summary": bounded_summary(origin.summary),
                "source": source,
                "asker": asker,
                "pending_chat_injection": origin.injection,
                "captured_at": origin.captured_at or timezone.now(),
                "provenance": origin.provenance,
            },
        )
        return message

    def capture_pending_chat(self, row: PendingChatInjection) -> "OwnerAskMessage | None":
        asker = Operator.objects.admin_with_slack_id(row.user_id)
        if asker is None:
            return None
        return self.capture(
            fingerprint=fingerprint_of(row.text),
            source=AskSource.SLACK_DM,
            durable_key=f"slack:{row.overlay}:{row.slack_ts}",
            asker=asker,
            origin=Origin(captured_at=row.received_at, injection=row),
        )

    def backfill_from_pending_chat(self) -> int:
        installed = installed_at()
        if installed is None:
            return 0
        missing = PendingChatInjection.objects.filter(
            user_id__in=Operator.objects.admin_slack_ids(), received_at__gte=installed, owner_ask_messages__isnull=True
        )
        return sum(self.capture_pending_chat(row) is not None for row in missing)

    def unfiled(self) -> models.QuerySet["OwnerAskMessage"]:
        return self.filter(disposition=Disposition.UNFILED)

    def request_messages(self) -> models.QuerySet["OwnerAskMessage"]:
        return self.exclude(_CAPTURE_ONLY)

    def captures_by(self, requester: Operator) -> models.QuerySet["OwnerAskMessage"]:
        return self.filter(_CAPTURE_ONLY, asker=requester)

    def eligible_for_automatic_filing(self) -> models.QuerySet["OwnerAskMessage"]:
        return self.request_messages().filter(asker__in=Operator.objects.admins())

    def owner_words(self) -> list[str | frozenset[str]]:
        """What no repository write may reproduce: the DMs core still holds, and each message as shingle digests."""
        texts = PendingChatInjection.objects.filter(user_id__in=Operator.objects.admin_slack_ids()).values_list(
            "text", flat=True
        )
        kept = self.filter(asker__in=Operator.objects.admins(include_inactive=True)).values_list(
            "shingle_digests", flat=True
        )
        return [*texts, *(frozenset(digests) for digests in kept if digests)]


class OwnerAskMessage(models.Model):
    text_sha256 = models.CharField(max_length=DIGEST_CHARACTERS)
    shingle_digests = models.JSONField(default=list, blank=True)
    source_ref = models.CharField(max_length=1024, blank=True, default="")
    summary = models.CharField(max_length=SUMMARY_CHARACTERS, blank=True, default="")
    source = models.CharField(max_length=16, choices=AskSource)
    durable_key = models.CharField(max_length=255, unique=True)
    pending_chat_injection = models.ForeignKey(
        "core.PendingChatInjection",
        null=True,
        blank=True,
        on_delete=models.SET_NULL,
        related_name="owner_ask_messages",
    )
    asker = models.ForeignKey("ops.Operator", on_delete=models.PROTECT, related_name="owner_ask_messages")
    captured_at = models.DateTimeField(default=timezone.now)
    provenance = models.JSONField(default=dict, blank=True)
    disposition = models.CharField(max_length=16, choices=Disposition, default=Disposition.UNFILED)
    disposition_reason = models.CharField(max_length=255, blank=True, default="")
    ask = models.ForeignKey(OwnerAsk, null=True, blank=True, on_delete=models.PROTECT, related_name="messages")
    deferred_question = models.ForeignKey("core.DeferredQuestion", null=True, blank=True, on_delete=models.PROTECT)

    objects = OwnerAskMessageManager()

    class Meta:
        ordering = ("captured_at", "pk")
        constraints = (
            models.CheckConstraint(
                condition=~Q(disposition=Disposition.FILED) | Q(ask__isnull=False),
                name="owner_ask_message_filed_names_its_ask",
            ),
            models.CheckConstraint(
                condition=~Q(disposition=Disposition.CARD_ANSWER) | Q(deferred_question__isnull=False),
                name="owner_ask_message_card_answer_names_its_card",
            ),
            models.CheckConstraint(
                condition=~Q(disposition=Disposition.NOT_AN_ASK) | ~Q(disposition_reason=""),
                name="owner_ask_message_not_an_ask_gives_a_reason",
            ),
        )

    def __str__(self) -> str:
        return f"{self.durable_key} {self.disposition}"

    @property
    def read_pointer(self) -> str:
        """Where a worker reads the owner's words: the stored ref, and for a Slack message the read its slot can run."""
        injection = self.pending_chat_injection
        if injection is None or not injection.channel:
            return self.source_ref
        return (
            f"{self.source_ref} (Slack channel {injection.channel}, message ts {injection.slack_ts}: read it with the "
            f'slack_thread_replies tool, channel="{injection.channel}" thread_ts="{injection.slack_ts}")'
        )

    def is_filed_onto(self, ask: OwnerAsk) -> bool:
        return self.disposition == Disposition.FILED and self.ask_id == ask.pk

    def file(
        self,
        *,
        summary: str = "",
        ask: OwnerAsk | None = None,
        title: str = "",
        ticket: Ticket | None = None,
        reason: str = "",
    ) -> OwnerAsk:
        with transaction.atomic():
            if ask is not None:
                ask.require_open()
            self.write_summary(summary)
            target = (
                ask
                or OwnerAsk.objects.exclude(origin=AskOrigin.OWNER).duplicate_of(self.text_sha256, ticket)
                or OwnerAsk.objects.create_from_message(self, title=title, ticket=ticket)
            )
            self._dispose(Disposition.FILED, ask=target, disposition_reason=reason)
        return target

    def write_summary(self, summary: str) -> None:
        written = bounded_summary(summary) or self.summary
        if not written:
            msg = (
                f"{self} has no summary: read {self.read_pointer} "
                f"and give one of at most {SUMMARY_CHARACTERS} characters"
            )
            raise OwnerAskError(msg)
        if digest(written) == self.text_sha256:
            msg = f"{self}: that summary repeats the message word for word, so it is a copy and not a summary"
            raise OwnerAskError(msg)
        if written != self.summary:
            OwnerAskMessage.objects.filter(pk=self.pk, disposition=Disposition.UNFILED).update(summary=written)
            self.summary = written

    def mark_as_owner_command(self, command: str) -> None:
        marked = OwnerAskMessage.objects.filter(pk=self.pk, disposition=Disposition.FILED, disposition_reason="")
        marked.update(disposition_reason=f"owner command: {command}")

    def mark_not_an_ask(self, reason: str) -> None:
        self._dispose(Disposition.NOT_AN_ASK, disposition_reason=reason)

    def mark_card_answer(self, question: DeferredQuestion) -> None:
        if question.answered_at is None:
            msg = f"question {question.pk} has no answer, so this message cannot be it"
            raise OwnerAskError(msg)
        self._dispose(Disposition.CARD_ANSWER, deferred_question=question)

    def _dispose(self, disposition: str, **fields: object) -> None:
        claimed = OwnerAskMessage.objects.filter(pk=self.pk, disposition=Disposition.UNFILED)
        if claimed.update(disposition=disposition, **fields) != 1:
            msg = f"{self} already has a disposition"
            raise OwnerAskError(msg)
        self.refresh_from_db()


@receiver(post_save, sender="core.PendingChatInjection", dispatch_uid="teatree.ops.owner_ask_slack_capture")
def capture_injected_dm(*, instance: PendingChatInjection, created: bool, **_kwargs: object) -> None:
    if not created:
        return
    try:
        with transaction.atomic():
            OwnerAskMessage.objects.capture_pending_chat(instance)
    except Exception:
        logger.exception("owner-ask capture failed for DM %s; the injection row stands, backfill recovers it", instance)


def is_a_message_an_admin_sent(pk: int) -> bool:
    return OwnerAskMessage.objects.filter(pk=pk, asker__in=Operator.objects.admins()).exists()


register_loop_row_kind(MESSAGE_ROW_KIND, LoopRowKind(is_a_message_an_admin_sent))
