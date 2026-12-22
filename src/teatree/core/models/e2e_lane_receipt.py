import uuid

from django.db import models
from django.utils import timezone

from teatree.utils.pr_ref import PrRef


class E2eLaneReceipt(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    host = models.CharField(max_length=255)
    repo = models.CharField(max_length=255)
    head_sha = models.CharField(max_length=40)
    spec = models.CharField(max_length=512)
    lane = models.CharField(max_length=255)
    target = models.CharField(max_length=16)
    tenant = models.CharField(max_length=64, blank=True)
    result = models.CharField(max_length=16)
    ran_at = models.DateTimeField(default=timezone.now)
    posted_url = models.URLField(max_length=512, blank=True, db_index=True)

    def __str__(self) -> str:
        return f"{self.lane}: {self.spec} at {self.head_sha[:12]}"

    def payload(self) -> dict[str, str | list[str]]:
        return {
            "receipt_id": str(self.id),
            "repo": self.repository_key,
            "head_sha": self.head_sha,
            "specs": [self.spec],
            "lane": self.lane,
            "target": self.target,
            "tenant": self.tenant,
            "result": self.result,
        }

    @property
    def repository_key(self) -> str:
        return f"{self.host}/{self.repo}"

    def matches_head(self, ref: PrRef, head_sha: str) -> bool:
        return (self.host, self.repo, self.head_sha) == (ref.host, ref.slug.casefold(), head_sha.casefold())

    @property
    def note_key(self) -> str:
        return f"run-{self.id}"

    def remember_publication(self, url: str) -> bool:
        return bool(
            type(self)
            .objects.filter(pk=self.pk)
            .filter(models.Q(posted_url="") | models.Q(posted_url=url))
            .update(posted_url=url)
        )
