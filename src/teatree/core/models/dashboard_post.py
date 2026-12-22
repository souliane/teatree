"""What the factory says to people on the dashboard: an answer threaded under a message, or a message of its own."""

from django.db import models
from django.utils import timezone


class DashboardPost(models.Model):
    overlay = models.CharField(max_length=64, blank=True, default="")
    ts = models.CharField(max_length=64, unique=True)
    thread_ts = models.CharField(max_length=64, blank=True, default="", db_index=True)
    key = models.CharField(max_length=255, blank=True, default="")
    text = models.TextField()
    posted_at = models.DateTimeField(default=timezone.now)

    class Meta:
        db_table = "teatree_dashboard_post"
        constraints = (
            models.UniqueConstraint(fields=["key"], condition=~models.Q(key=""), name="dashboard_post_key_unique"),
        )

    def __str__(self) -> str:
        return f"dashboard post {self.ts}"
