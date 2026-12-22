"""A part branch is a local working branch of one part: no push path publishes it, only the ticket's own branch."""

from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase

from teatree.core.models import Ticket
from teatree.core.task_parts.branches import part_branch_name
from teatree.started_tickets import push_job
from teatree.started_tickets.factory_branch import factory_branch_name

SHA = "a" * 40


class TestAPartBranchIsNeverPushed(TestCase):
    def setUp(self) -> None:
        self.ticket = Ticket.objects.create(issue_url="https://gitlab.com/acme/widgets/-/issues/12")
        self.branch = factory_branch_name(ticket_number="12", description="feat: keep widgets")

    def _push(self, branch: str, *, tip_unmoved: bool = False) -> tuple[push_job.Push, bool]:
        with ExitStack() as stack:
            push = stack.enter_context(patch("teatree.started_tickets.push_job.push_branch"))
            if tip_unmoved:
                stack.enter_context(patch("teatree.started_tickets.push_job.local_tip", return_value=SHA))
                stack.enter_context(
                    patch(
                        "teatree.started_tickets.push_job.BranchRef.resolve",
                        return_value=SimpleNamespace(name=branch),
                    )
                )
            request = push_job.Request(path="/tmp/checkout", branch=branch, sha=SHA)
            [pushed] = push_job.push_now(self.ticket.pk, [request])["pushes"]
        return pushed, push.called

    def test_the_branch_of_a_part_is_refused_and_nothing_reaches_the_forge(self) -> None:
        pushed, reached_the_forge = self._push(part_branch_name(self.branch, "api"))

        assert not pushed["landed"]
        assert "part branch" in pushed["detail"]
        assert not reached_the_forge

    def test_a_part_branch_with_no_factory_prefix_is_not_renamed_into_the_tickets_branch(self) -> None:
        pushed, reached_the_forge = self._push(part_branch_name("fix-widgets", "api"))

        assert pushed["branch"] == part_branch_name("fix-widgets", "api")
        assert not reached_the_forge

    def test_the_tickets_own_branch_is_still_pushed(self) -> None:
        _, reached_the_forge = self._push(self.branch, tip_unmoved=True)

        assert reached_the_forge
