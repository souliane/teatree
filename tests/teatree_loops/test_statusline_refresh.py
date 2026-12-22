"""A statusline-render run queued by an earlier image drains: it finishes and queues nothing after it."""

from django.test import TestCase
from django_tasks_db.models import DBTaskResult

from teatree.loops.statusline_refresh import render_statusline


class TestTheRetiredChainDrains(TestCase):
    def test_a_queued_run_finishes_and_does_not_re_arm(self) -> None:
        assert render_statusline.call() == {"status": "retired"}
        assert not DBTaskResult.objects.filter(task_path__endswith="render_statusline").exists()
