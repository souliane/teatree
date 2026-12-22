from dataclasses import dataclass
from datetime import timedelta
from typing import ClassVar

from django.db import models
from django.utils import timezone

CAPABLE_SECONDS = 60
DENIED_SECONDS = 300


@dataclass(frozen=True, slots=True)
class Verdict:
    capable: bool
    access_level: int | None
    account: str
    reason: str


class CapabilityFactManager(models.Manager["CapabilityFact"]):
    def fresh(self, project_path: str, action: str, token_fingerprint: str) -> "CapabilityFact | None":
        return (
            self.unexpired()
            .filter(project_path=project_path, action=action, token_fingerprint=token_fingerprint)
            .first()
        )

    def last_measured(self, project_path: str, action: str, token_fingerprint: str) -> "CapabilityFact | None":
        return self.filter(project_path=project_path, action=action, token_fingerprint=token_fingerprint).first()

    def unexpired(self) -> "models.QuerySet[CapabilityFact]":
        return self.filter(expires_at__gt=timezone.now())

    def for_project(self, project_path: str) -> "models.QuerySet[CapabilityFact]":
        return self.unexpired().filter(project_path=project_path).order_by("action", "measured_at")

    def record(self, project_path: str, action: str, token_fingerprint: str, verdict: "Verdict") -> "CapabilityFact":
        now = timezone.now()
        seconds = CAPABLE_SECONDS if verdict.capable else DENIED_SECONDS
        fact, _ = self.update_or_create(
            project_path=project_path,
            action=action,
            token_fingerprint=token_fingerprint,
            defaults={
                "capable": verdict.capable,
                "access_level": verdict.access_level,
                "account": verdict.account,
                "reason": verdict.reason,
                "measured_at": now,
                "expires_at": now + timedelta(seconds=seconds),
            },
        )
        return fact

    def deny(self, project_path: str, action: str, token_fingerprint: str, *, reason: str) -> "CapabilityFact":
        return self.record(
            project_path,
            action,
            token_fingerprint,
            Verdict(capable=False, access_level=None, account="", reason=reason),
        )


class CapabilityFact(models.Model):
    """What GitLab last said a token may do on a project for an action; shared by every process through the database."""

    project_path = models.CharField(max_length=512)
    action = models.CharField(max_length=16)
    token_fingerprint = models.CharField(max_length=16)
    capable = models.BooleanField()
    access_level = models.PositiveSmallIntegerField(null=True, blank=True)
    account = models.CharField(max_length=255, blank=True, default="")
    reason = models.CharField(max_length=255, blank=True, default="")
    measured_at = models.DateTimeField()
    expires_at = models.DateTimeField(db_index=True)

    objects = CapabilityFactManager()

    class Meta:
        constraints: ClassVar = [
            models.UniqueConstraint(
                fields=["project_path", "action", "token_fingerprint"], name="capability_fact_one_per_token_action"
            )
        ]

    def __str__(self) -> str:
        return (
            f"{self.project_path} {self.action} fp:{self.token_fingerprint} {'capable' if self.capable else 'denied'}"
        )
