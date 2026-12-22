from collections.abc import Iterable
from datetime import datetime, timedelta

from django.db import models
from django.utils import timezone

UNREADABLE_LINK_RETRY_AFTER = timedelta(days=1)
UNREADABLE_LINK_COUNTED_FOR = timedelta(days=2)


class UnreadableBroadcastLinkManager(models.Manager["UnreadableBroadcastLink"]):
    def for_urls(self, urls: Iterable[str]) -> "dict[str, UnreadableBroadcastLink]":
        return {link.url: link for link in self.filter(url__in=urls)}

    def remember(self, url: str, repository: str, status: int) -> None:
        now = timezone.now()
        self.update_or_create(url=url, defaults={"repository": repository, "http_status": status, "checked_at": now})
        self.filter(checked_at__lte=now - UNREADABLE_LINK_COUNTED_FOR).delete()

    def forget(self, url: str) -> None:
        self.filter(url=url).delete()

    def counted(self) -> "list[UnreadableBroadcastLink]":
        recent = self.filter(checked_at__gt=timezone.now() - UNREADABLE_LINK_COUNTED_FOR)
        return list(recent.order_by("-checked_at", "url"))


class UnreadableBroadcastLink(models.Model):
    """A review-request link the bot's forge token cannot read, kept so it is not re-read on every tick."""

    url = models.CharField(max_length=500, unique=True)
    repository = models.CharField(max_length=255)
    http_status = models.PositiveSmallIntegerField()
    first_seen_at = models.DateTimeField(auto_now_add=True)
    checked_at = models.DateTimeField()

    objects = UnreadableBroadcastLinkManager()

    def __str__(self) -> str:
        return f"{self.url} (HTTP {self.http_status})"

    def is_due(self, now: datetime) -> bool:
        return self.checked_at <= now - UNREADABLE_LINK_RETRY_AFTER
