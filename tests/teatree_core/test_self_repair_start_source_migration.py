"""The 0005 data migration restamps a self-repair start approval recorded under its old label, and back."""

from importlib import import_module

from django.apps import apps
from django.test import TestCase

from teatree.core.models import Ticket
from teatree.core.models.ticket_start_record import StartSource

_MIGRATION = import_module("teatree.core.migrations.0005_self_repair_start_source")
_OLD_LABEL = "self repair: the factory filed this ticket for a real fault it found itself, one repair at a time"


class TestASelfRepairStartApprovalReadsItsCurrentLabel(TestCase):
    def _approved(self, source: str) -> Ticket:
        return Ticket.objects.create(overlay="t3-teatree", extra={"start_approval": {"source": source, "by": "t3"}})

    def test_a_row_with_the_old_label_is_restamped_and_restored_and_no_other_row_is_touched(self) -> None:
        old = self._approved(_OLD_LABEL)
        other = self._approved("an admin's yes")

        _MIGRATION.forwards(apps, None)

        old.refresh_from_db()
        other.refresh_from_db()
        assert old.extra["start_approval"] == {"source": str(StartSource.SELF_REPAIR), "by": "t3"}
        assert other.extra["start_approval"] == {"source": "an admin's yes", "by": "t3"}

        _MIGRATION.backwards(apps, None)

        old.refresh_from_db()
        assert old.extra["start_approval"]["source"] == _OLD_LABEL
