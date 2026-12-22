"""The extracted news block remains wired into both phase contexts."""

from django.test import TestCase

from teatree.agents.phase_blocks import phase_specific_lines
from teatree.agents.scanning_news_phase_block import scanning_news_phase_lines
from teatree.core.models import Session, Task, Ticket


class TestScanningNewsPhaseBlock(TestCase):
    def test_the_brief_requires_article_decisions(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="scanning_news")
        expected = scanning_news_phase_lines()

        lines = phase_specific_lines(task, [])
        assert all(line in lines for line in expected)
        assert "article_suggestions" in "\n".join(lines)
        assert "backlog_checked" in "\n".join(lines)
        assert "source_reads" in "\n".join(lines)
