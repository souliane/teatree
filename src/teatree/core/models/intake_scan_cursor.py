"""Where intake's last discovery pass stopped, and whether it finished.

The scanner walks candidates oldest-filed first under a scan deadline it owns alone. A
pass that runs out of budget resumes where it stopped, so the newest issues are reached.
One row per overlay carries the cycle's examined URLs, so the next pass keeps non-nit
priority without repeating work, and the incomplete-pass streak, so ``t3 doctor check``
can say the queue is not draining rather than leaving it to a WARN in the worker log.
"""

import datetime as dt
from typing import ClassVar

from django.db import models
from django.utils import timezone

#: Consecutive incomplete passes before the doctor calls the queue stalled. One short pass is
#: ordinary under load; three in a row means the frontier is not being reached at all.
INCOMPLETE_PASS_ALARM = 3


class IntakeScanCursorManager(models.Manager["IntakeScanCursor"]):
    """Read the resume point, and record what each pass managed to cover."""

    def resume_after(self, overlay: str) -> str:
        """The last issue examined in an unfinished cycle, or ``""`` after completion."""
        row = self.filter(overlay=overlay).first()
        if row is None or not row.consecutive_incomplete_passes:
            return ""
        return row.last_issue_url

    def examined_urls(self, overlay: str) -> frozenset[str]:
        """Issues already examined in the unfinished cycle, independent of priority order."""
        row = self.filter(overlay=overlay).first()
        if row is None or not row.consecutive_incomplete_passes:
            return frozenset()
        return frozenset(row.covered())

    def begin_pass(self, overlay: str) -> None:
        """Count a pass as unfinished from its first step, so one the tick cuts short still shows."""
        row, _ = self.get_or_create(overlay=overlay)
        if not row.consecutive_incomplete_passes:
            row.examined_issue_urls = []
            row.last_issue_url = ""
            row.last_issue_created_at = None
        row.consecutive_incomplete_passes += 1
        row.last_incomplete_at = timezone.now()
        row.save()

    def checkpoint(
        self,
        overlay: str,
        *,
        examined_issue_urls: tuple[str, ...],
        last_issue_created_at: dt.datetime | None,
    ) -> None:
        """Add what a running pass has examined; ``begin_pass`` already counted the pass."""
        row, _ = self.get_or_create(overlay=overlay)
        row.examined_issue_urls = sorted(row.covered() | set(examined_issue_urls))
        row.last_issue_url = examined_issue_urls[-1]
        row.last_issue_created_at = last_issue_created_at
        row.save()

    def record_pass(
        self,
        overlay: str,
        *,
        last_issue_url: str,
        last_issue_created_at: dt.datetime | None = None,
        complete: bool,
        now: dt.datetime | None = None,
    ) -> "IntakeScanCursor":
        """Stamp where the pass stopped; a complete pass clears the incomplete streak."""
        return self.record_batch(
            overlay,
            examined_issue_urls=(last_issue_url,) if last_issue_url else (),
            last_issue_created_at=last_issue_created_at,
            complete=complete,
            now=now,
        )

    def record_batch(
        self,
        overlay: str,
        *,
        examined_issue_urls: tuple[str, ...],
        last_issue_created_at: dt.datetime | None = None,
        complete: bool,
        now: dt.datetime | None = None,
    ) -> "IntakeScanCursor":
        """Accumulate cycle coverage separately from the last examined issue."""
        moment = now or timezone.now()
        row, _ = self.get_or_create(overlay=overlay)
        if complete:
            row.examined_issue_urls = []
            row.consecutive_incomplete_passes = 0
            row.last_complete_at = moment
        else:
            previous = (
                set(row.examined_issue_urls or [row.last_issue_url]) if row.consecutive_incomplete_passes else set()
            )
            row.examined_issue_urls = sorted(previous | set(examined_issue_urls))
            row.consecutive_incomplete_passes += 1
            row.last_incomplete_at = moment
        row.last_issue_url = examined_issue_urls[-1] if examined_issue_urls else ""
        row.last_issue_created_at = last_issue_created_at
        row.save()
        return row

    def stalled(self, *, threshold: int = INCOMPLETE_PASS_ALARM) -> "models.QuerySet[IntakeScanCursor]":
        """Every overlay whose intake has failed to complete a pass *threshold* times running."""
        return self.filter(consecutive_incomplete_passes__gte=threshold).order_by("overlay")


class IntakeScanCursor(models.Model):
    """One overlay's intake resume point and pass health."""

    overlay = models.CharField(max_length=64, blank=True, default="", unique=True)
    #: The last candidate examined; cycle history determines what remains to scan.
    last_issue_url = models.URLField(max_length=512, blank=True, default="")
    last_issue_created_at = models.DateTimeField(null=True, blank=True)
    examined_issue_urls = models.JSONField(default=list, blank=True)
    consecutive_incomplete_passes = models.PositiveIntegerField(default=0)
    last_incomplete_at = models.DateTimeField(null=True, blank=True)
    last_complete_at = models.DateTimeField(null=True, blank=True)
    updated_at = models.DateTimeField(auto_now=True)

    objects: ClassVar[IntakeScanCursorManager] = IntakeScanCursorManager()

    class Meta:
        db_table = "teatree_intake_scan_cursor"
        verbose_name = "intake scan cursor"

    def __str__(self) -> str:
        return f"{self.overlay or '(global)'} @ {self.last_issue_url or '(start)'}"

    def covered(self) -> set[str]:
        return set(self.examined_issue_urls or filter(None, [self.last_issue_url]))

    def report(self) -> str:
        """The doctor's one-line account of a stalled intake queue."""
        return (
            f"{self.overlay or '(global)'}: {self.consecutive_incomplete_passes} intake passes in a row ran out of "
            f"budget before finishing; the walk is resuming at {self.last_issue_url or 'the oldest candidate'}"
        )
