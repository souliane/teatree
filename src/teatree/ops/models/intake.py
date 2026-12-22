from datetime import datetime

from django.db import models
from django.utils import timezone

from teatree.core.models import UnclaimedIntakeCandidate


class IntakeHoldEpisodeManager(models.Manager["IntakeHoldEpisode"]):
    def begin(self, overlay: str, now: datetime) -> "IntakeHoldEpisode":
        return self.get_or_create(overlay=overlay, defaults={"since": now})[0]

    def clear(self, overlay: str) -> None:
        episode = self.filter(overlay=overlay)
        if episode.exists():
            episode.delete()


class IntakeHoldEpisode(models.Model):
    """Since when intake has held back a waiting issue without a break; its start keys the one message about it."""

    overlay = models.CharField(max_length=64, unique=True)
    since = models.DateTimeField()

    objects = IntakeHoldEpisodeManager()

    def __str__(self) -> str:
        return f"intake hold {self.overlay} since {self.since:%Y-%m-%d %H:%M}"


class IntakeWaitingNoteManager(models.Manager["IntakeWaitingNote"]):
    def awaiting_note(self, overlay: str, now: datetime) -> "models.QuerySet[UnclaimedIntakeCandidate]":
        """Candidates waiting past the doctor's threshold with no note and no refusal recorded, oldest first."""
        handled = self.filter(overlay=overlay).values("issue_url")
        starved = UnclaimedIntakeCandidate.objects.starved(now=now).filter(overlay=overlay)
        return starved.exclude(issue_url__in=handled)

    def refused(self, overlay: str) -> list[str]:
        """The refused issues still waiting in the ledger, oldest refusal first."""
        waiting = UnclaimedIntakeCandidate.objects.filter(overlay=overlay).values("issue_url")
        refused = self.filter(overlay=overlay, issue_url__in=waiting).exclude(refused="")
        return list(refused.order_by("pk").values_list("issue_url", flat=True))

    def record(self, overlay: str, issue_url: str, *, comment_id: int = 0, refused: str = "") -> None:
        self.get_or_create(
            overlay=overlay, issue_url=issue_url, defaults={"comment_id": comment_id, "refused": refused}
        )


class IntakeWaitingNote(models.Model):
    """An issue intake has answered once: it got a status note (``comment_id``) or was refused one (``refused``)."""

    overlay = models.CharField(max_length=64)
    issue_url = models.URLField(max_length=512)
    comment_id = models.PositiveBigIntegerField(default=0)
    refused = models.CharField(max_length=512, blank=True, default="")
    recorded_at = models.DateTimeField(default=timezone.now)

    objects = IntakeWaitingNoteManager()

    class Meta:
        constraints = (models.UniqueConstraint(fields=["overlay", "issue_url"], name="unique_intake_waiting_note"),)

    def __str__(self) -> str:
        return f"{self.overlay}: {self.issue_url} {'refused' if self.refused else 'noted'}"
