from django.db import models, transaction
from django.utils import timezone

from teatree.core.asking.decision_markers import REFUSAL_MARKER_PREFIX
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.models import DeferredQuestion, Ticket
from teatree.operators.operator_handle import canonical_handle
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import RawAPIDict
from teatree.utils.url_slug import issue_url_forms


class RefusalKind(models.TextChoices):
    UNREGISTERED_ASSIGNEE = "unregistered_assignee"
    UNROUTED = "unrouted"
    FOREIGN_LOOP_LABEL = "foreign_loop_label"


class IntakeRefusalNoticeManager(models.Manager["IntakeRefusalNotice"]):
    def note(self, url: str, kind: str, subject: str = "", *, detail: str = "") -> "IntakeRefusalNotice":
        return self.get_or_create(
            issue_url=issue_url_forms(url)[0],
            kind=kind,
            subject=subject,
            defaults={"detail": detail},
        )[0]

    def note_issue(self, issue: RawAPIDict, kind: str, subjects: tuple[str, ...]) -> None:
        url = issue.get("web_url")
        if not isinstance(url, str) or not url or issue.get("state") != "opened":
            return
        claimed = Ticket.objects.filter(overlay=FACTORY_OVERLAY, issue_url__in=issue_url_forms(url)).exists()
        if claimed and kind != RefusalKind.FOREIGN_LOOP_LABEL:
            return
        for subject in subjects:
            self.note(
                url,
                kind,
                canonical_handle(subject) if kind == RefusalKind.UNREGISTERED_ASSIGNEE else subject,
                detail="already in flight" if claimed else "",
            )

    def awaiting_card(self) -> "models.QuerySet[IntakeRefusalNotice]":
        return self.filter(question__isnull=True).order_by("pk")

    def awaiting_comment(self) -> "models.QuerySet[IntakeRefusalNotice]":
        return self.filter(kind=RefusalKind.UNREGISTERED_ASSIGNEE, comment_id=0, comment_refusal="").order_by("pk")

    def settled_by_claim(self) -> "models.QuerySet[IntakeRefusalNotice]":
        urls = {
            issue_url_forms(url)[0]
            for url in Ticket.objects.filter(overlay=FACTORY_OVERLAY).values_list("issue_url", flat=True)
        }
        return self.filter(issue_url__in=urls).exclude(kind=RefusalKind.FOREIGN_LOOP_LABEL)


class IntakeRefusalNotice(models.Model):
    issue_url = models.URLField(max_length=512)
    kind = models.CharField(max_length=32, choices=RefusalKind.choices)
    subject = models.CharField(max_length=255, blank=True, default="")
    detail = models.CharField(max_length=512, blank=True, default="")
    question = models.ForeignKey(DeferredQuestion, null=True, blank=True, on_delete=models.SET_NULL)
    comment_id = models.PositiveBigIntegerField(default=0)
    comment_refusal = models.CharField(max_length=512, blank=True, default="")
    created_at = models.DateTimeField(default=timezone.now)

    objects = IntakeRefusalNoticeManager()

    class Meta:
        constraints = (
            models.UniqueConstraint(fields=["issue_url", "kind", "subject"], name="unique_intake_refusal_notice"),
        )

    def __str__(self) -> str:
        return f"{self.kind}: {self.issue_url} {self.subject}"

    def record_card(self, question: str, card: QuestionCard) -> None:
        with transaction.atomic():
            row = type(self).objects.select_for_update().get(pk=self.pk)
            if row.question is None:
                row.question = DeferredQuestion.record(
                    question, dedupe_marker=f"{REFUSAL_MARKER_PREFIX}{self.pk}", card=card
                )
                row.save(update_fields=["question"])

    def record_comment(self, *, comment_id: int = 0, refusal: str = "") -> None:
        self.comment_id, self.comment_refusal = comment_id, refusal[:512]
        self.save(update_fields=["comment_id", "comment_refusal"])
