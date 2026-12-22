"""A worker still on the previous image keeps publishing its figures once the live session column exists."""

from django.db.migrations.loader import MigrationLoader
from django.test import TestCase
from django.utils import timezone

from teatree.core.models import FactoryFigures


class TestRollingUpgrade(TestCase):
    def test_the_previous_image_can_still_insert_a_figures_row(self) -> None:
        state = MigrationLoader(None).project_state([("core", "0015_remove_devops_thread_loop")])
        previous = state.apps.get_model("core", "FactoryFigures")

        row = previous.objects.create(worker="old-worker", published_at=timezone.now(), figures={"queued": 1})

        assert FactoryFigures.objects.get(pk=row.pk).live_sessions is None
