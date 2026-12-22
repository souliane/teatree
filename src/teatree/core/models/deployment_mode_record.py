"""The deployment mode this instance recorded at its first init: one row, which only the admin verb changes."""

from typing import ClassVar

from django.db import models

from teatree.deployment_mode import DeploymentMode
from teatree.deployment_mode_record import RECORD_ID, RECORD_TABLE


class DeploymentModeRecordManager(models.Manager["DeploymentModeRecord"]):
    def recorded(self) -> DeploymentMode | None:
        mode = self.filter(pk=RECORD_ID).values_list("mode", flat=True).first()
        return None if mode is None else DeploymentMode(mode)

    def record_first(self, mode: DeploymentMode) -> DeploymentMode:
        """Record *mode* when nothing is recorded yet; the mode recorded is returned either way."""
        record, _created = self.get_or_create(pk=RECORD_ID, defaults={"mode": mode})
        return DeploymentMode(record.mode)

    def change_to(self, mode: DeploymentMode) -> DeploymentMode | None:
        """Record *mode* in place of the one recorded, which is returned."""
        previous = self.recorded()
        self.update_or_create(pk=RECORD_ID, defaults={"mode": mode})
        return previous


class DeploymentModeRecord(models.Model):
    id = models.PositiveSmallIntegerField(primary_key=True, default=RECORD_ID)
    mode = models.CharField(max_length=16, choices=[(mode.value, mode.value) for mode in DeploymentMode])
    recorded_at = models.DateTimeField(auto_now_add=True)
    changed_at = models.DateTimeField(auto_now=True)

    objects: ClassVar[DeploymentModeRecordManager] = DeploymentModeRecordManager()

    class Meta:
        db_table = RECORD_TABLE
        constraints: ClassVar = [
            models.CheckConstraint(condition=models.Q(id=RECORD_ID), name="deployment_mode_record_singleton")
        ]

    def __str__(self) -> str:
        return f"deployment-mode<{self.mode}>"
