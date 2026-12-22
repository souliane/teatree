from datetime import datetime
from typing import ClassVar

from django.db import models

MERGE_REQUESTS = "merge_request"
JOBS = "job"
ISSUES = "issue"


class ReplayCursorQuerySet(models.QuerySet):
    def read_until(self, *, project: str, family: str) -> datetime | None:
        return self.filter(project=project, family=family).values_list("read_until", flat=True).first()

    def projects_read_since(self, since: datetime) -> frozenset[str]:
        """The projects whose merge requests were listed since *since*; a job cursor says nothing about them."""
        fresh = self.filter(family=MERGE_REQUESTS, read_until__gte=since)
        return frozenset(fresh.values_list("project", flat=True))

    def advance(self, *, project: str, family: str, to: datetime) -> None:
        """Move the cursor forward only, so a slow replay finishing late never reopens a window another one closed."""
        row, created = self.get_or_create(project=project, family=family, defaults={"read_until": to})
        if not created:
            self.filter(pk=row.pk, read_until__lt=to).update(read_until=to)


class ReplayCursor(models.Model):
    """How far one project's changes of one event family were listed from the forge and handed to ``ingest``."""

    project = models.CharField(max_length=255)
    family = models.CharField(max_length=32)
    read_until = models.DateTimeField()

    MERGE_REQUESTS: ClassVar = MERGE_REQUESTS
    JOBS: ClassVar = JOBS
    ISSUES: ClassVar = ISSUES

    objects = ReplayCursorQuerySet.as_manager()

    class Meta:
        db_table = "teatree_replay_cursor"
        constraints: ClassVar = [models.UniqueConstraint(fields=["project", "family"], name="uniq_replay_cursor")]

    def __str__(self) -> str:
        return f"{self.project} {self.family} until {self.read_until:%Y-%m-%d %H:%M}"

    @staticmethod
    def project_key(forge: str, slug: str) -> str:
        """The cursor's project: a GitLab path as it is, another forge's slug under its name, so the two never meet."""
        return slug if forge == "gitlab" else f"{forge}:{slug}"
