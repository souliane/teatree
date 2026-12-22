from typing import TYPE_CHECKING, ClassVar

from django.db import models
from django.utils import timezone

from teatree.core.models.reviewer_identity import is_non_reviewer_role
from teatree.core.review.critic_rubric import llm_items
from teatree.merge_gates.merge_gates import MERGE_TRANSITION

if TYPE_CHECKING:
    from teatree.core.models import DeferredQuestion, Ticket


class CriticWaiverError(ValueError):
    pass


class CriticItemWaiver(models.Model):
    """The owner's waiver of one LLM merge-critic item on a ticket, for all its merge requests; nothing else is."""

    ticket = models.ForeignKey("core.Ticket", on_delete=models.CASCADE, related_name="critic_item_waivers")
    slug = models.CharField(max_length=64)
    approved_by = models.CharField(max_length=255)
    why = models.TextField()
    question = models.ForeignKey(
        "core.DeferredQuestion", null=True, blank=True, on_delete=models.SET_NULL, related_name="+"
    )
    created_at = models.DateTimeField(default=timezone.now)

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(fields=["ticket", "slug"], name="uniq_critic_item_waiver_ticket_slug")
        ]

    def __str__(self) -> str:
        return f"critic-waiver<ticket={self.ticket_id} {self.slug} by {self.approved_by}>"  # ty: ignore[unresolved-attribute]

    @staticmethod
    def approver_refusal(approved_by: str) -> str:
        approver = approved_by.strip()
        if approver and not is_non_reviewer_role(approver):
            return ""
        return f"{approved_by!r} cannot waive a critic item: a waiver is the human owner's, never an agent's"

    @classmethod
    def grant(
        cls, *, ticket: "Ticket", slug: str, approved_by: str, why: str, question: "DeferredQuestion | None" = None
    ) -> "CriticItemWaiver":
        waivable = {item.slug for item in llm_items(MERGE_TRANSITION)}
        if slug not in waivable:
            msg = f"{slug!r} is not an LLM merge-critic item ({', '.join(sorted(waivable))}); nothing else is waivable"
            raise CriticWaiverError(msg)
        if refusal := cls.approver_refusal(approved_by):
            raise CriticWaiverError(refusal)
        if not (reason := why.strip()):
            msg = "a waiver states why: who waived the item, when and why are all recorded on the waiver"
            raise CriticWaiverError(msg)
        waiver, _ = cls.objects.update_or_create(
            ticket=ticket,
            slug=slug,
            defaults={"approved_by": approved_by.strip(), "why": reason, "question": question},
        )
        return waiver

    @classmethod
    def waived_slugs(cls, ticket: "Ticket") -> frozenset[str]:
        return frozenset(cls.objects.filter(ticket=ticket).values_list("slug", flat=True))
