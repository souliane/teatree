"""Where a scan the deadline cut short last stopped in its ordered list, so the next pass resumes after it.

Two scans read lists longer than one pass: the review-channel history (Slack returns it newest first) and the
PR sweep's open merge requests. Without the cursor each pass starts from the head again and never reaches the tail.
"""

from collections.abc import Callable
from typing import ClassVar

from django.db import models


class ScanCursorManager(models.Manager["ScanCursor"]):
    def last_read(self, scope: str) -> str | None:
        """The item last read in *scope*, or ``None`` when no scan stopped there."""
        return self.filter(scope=scope).values_list("last_read", flat=True).first()

    def resumed[T](self, scope: str, ordered: list[T], *, key: Callable[[T], object]) -> list[T]:
        """*ordered* starting after the item last read in *scope*; unchanged when that item is gone."""
        after = self.last_read(scope)
        position = next((i for i, item in enumerate(ordered) if key(item) == after), None)
        if position is None:
            return ordered
        return [*ordered[position + 1 :], *ordered[: position + 1]]

    def read(self, scope: str, last_read: str) -> None:
        self.update_or_create(scope=scope, defaults={"last_read": last_read})

    def finish(self, scope: str) -> None:
        self.filter(scope=scope).delete()

    def finish_under(self, prefix: str) -> None:
        """Forget every scope that starts with *prefix*."""
        self.filter(scope__startswith=prefix).delete()


class ScanCursor(models.Model):
    # The columns keep the names they had when only the review-channel scan used this table.
    scope = models.CharField(max_length=64, unique=True, db_column="channel")
    last_read = models.CharField(max_length=255, db_column="last_read_ts")
    updated_at = models.DateTimeField(auto_now=True)

    objects: ClassVar[ScanCursorManager] = ScanCursorManager()

    class Meta:
        db_table = "teatree_broadcast_scan_cursor"

    def __str__(self) -> str:
        return f"{self.scope} after {self.last_read}"
