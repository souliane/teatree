from django.db import models


class TaskStatus(models.TextChoices):
    PENDING = "pending", "Pending"
    CLAIMED = "claimed", "Claimed"
    COMPLETED = "completed", "Completed"
    FAILED = "failed", "Failed"

    @classmethod
    def active(cls) -> frozenset["TaskStatus"]:
        """The states a task is still being worked in — the active half of the partition."""
        return frozenset({cls.PENDING, cls.CLAIMED})

    @classmethod
    def terminal(cls) -> frozenset["TaskStatus"]:
        """The states a task is finished in — the terminal half of the partition."""
        return frozenset({cls.COMPLETED, cls.FAILED})
