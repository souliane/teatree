"""A branch counts as published only on an overlay's answer: no answer, no checkout or a failed read is a no."""

from unittest.mock import MagicMock, patch

from django.test import TestCase

from teatree.agents import unpublished_work
from teatree.agents.unpublished_work import proved_published
from teatree.core.models import Ticket, Worktree


def _ticket(*, branch: str = "factory/1-topic") -> Ticket:
    ticket = Ticket.objects.create()
    Worktree.objects.create(ticket=ticket, repo_path="repo", branch=branch)
    return ticket


class TestProvedPublished(TestCase):
    def test_an_overlay_reading_every_branch_as_pushed_is_a_yes(self) -> None:
        with patch.object(unpublished_work, "_overlay_answer", return_value=MagicMock(return_value="")):
            assert proved_published(_ticket()) is True

    def test_no_overlay_answering_is_a_no(self) -> None:
        with patch.object(unpublished_work, "_overlay_answer", return_value=None):
            assert proved_published(_ticket()) is False

    def test_a_ticket_with_no_branch_checkout_is_a_no(self) -> None:
        with patch.object(unpublished_work, "_overlay_answer", return_value=MagicMock(return_value="")):
            assert proved_published(_ticket(branch="")) is False

    def test_a_read_that_raises_is_a_no(self) -> None:
        unreadable = MagicMock(side_effect=OSError("remote unreachable"))
        with (
            patch.object(unpublished_work, "_overlay_answer", return_value=unreadable),
            self.assertLogs(unpublished_work.logger, "ERROR"),
        ):
            assert proved_published(_ticket()) is False

    def test_a_branch_ahead_of_its_remote_is_a_no(self) -> None:
        ahead = MagicMock(return_value="1 commit is on no remote")
        with patch.object(unpublished_work, "_overlay_answer", return_value=ahead):
            assert proved_published(_ticket()) is False
