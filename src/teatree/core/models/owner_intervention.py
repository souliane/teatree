"""An admin's answer the factory had to ask for, kept as a learning gap until a corrective rule closes it."""

from typing import TYPE_CHECKING

from django.db import models
from django.utils import timezone

from teatree.core.models.deferred_question import DeferredQuestion


class OwnerInterventionManager(models.Manager["OwnerIntervention"]):
    def note(self, question: DeferredQuestion) -> None:
        if question.answered_by_an_admin:
            self.get_or_create(question=question)


class OwnerIntervention(models.Model):
    if TYPE_CHECKING:
        question_id: int

    question = models.OneToOneField(DeferredQuestion, on_delete=models.CASCADE, related_name="intervention")
    is_gap = models.BooleanField(default=True)
    created_at = models.DateTimeField(default=timezone.now)

    objects = OwnerInterventionManager()

    class Meta:
        db_table = "teatree_owner_intervention"

    def __str__(self) -> str:
        return f"owner intervention on question {self.question_id}"
