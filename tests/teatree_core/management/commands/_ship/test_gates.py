"""``pr create``'s shipping gate refuses a pre-PR ticket whose latest self-review held."""

import tempfile
from pathlib import Path
from typing import cast

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.management.commands._ship.gates import check_shipping_gate
from teatree.core.models import Session, Task, Ticket
from tests._git_repo import run_git
from tests.factories import WorktreeFactory
from tests.teatree_core._self_review_helpers import HELD_SHA, author_ticket, completed_self_review, head
from tests.teatree_core.models._shared import _init_repo_with_branch
from tests.teatree_core.pr_command._shared import _code_host, _gates_pass, _ship_externals, _shippable_ticket

READABLE_HEAD = "f" * 40


def _attested_ticket(state: str = Ticket.State.TESTED) -> Ticket:
    ticket = author_ticket(state=state)
    session = Session.objects.create(ticket=ticket)
    session.visit_phase("testing")
    session.visit_phase("reviewing")
    return ticket


class TestAHeldSelfReviewBlocksShipping(TestCase):
    def test_a_pre_pr_hold_is_refused_naming_the_task_and_head(self) -> None:
        ticket = _attested_ticket()
        held = completed_self_review(ticket, "hold")

        failure = check_shipping_gate(ticket)

        assert failure is not None
        assert failure["allowed"] is False
        assert f"reviewing task {held.pk}" in failure["error"]
        assert HELD_SHA in failure["error"]
        assert f"rework-hold {ticket.pk}" in failure["hint"]
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED

    def test_a_merge_safe_self_review_reaches_self_reviewed(self) -> None:
        ticket = _attested_ticket()
        completed_self_review(ticket, "hold")
        completed_self_review(ticket, "merge_safe")

        assert check_shipping_gate(ticket, head=HELD_SHA) is None
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED

    def test_a_ticket_with_its_pr_open_is_never_refused_for_a_hold(self) -> None:
        ticket = _attested_ticket(state=Ticket.State.PR_OPENED)
        completed_self_review(ticket, "hold")

        assert check_shipping_gate(ticket) is None

    def test_a_hold_from_the_shipped_cycle_does_not_refuse_the_follow_up(self) -> None:
        ticket = _attested_ticket(state=Ticket.State.DELIVERED)
        completed_self_review(ticket, "hold")
        ticket.reopen_for_followup()
        ticket.save()
        completed_self_review(ticket, "merge_safe", reviewed_sha=head(9))

        assert check_shipping_gate(ticket, head=head(9)) is None


class TestTheExactHeadMustBeSelfReviewedBeforeTheMrOpens(TestCase):
    def test_a_head_no_self_review_judged_is_refused_and_its_review_queued(self) -> None:
        ticket = _attested_ticket(state=Ticket.State.SELF_REVIEWED)
        completed_self_review(ticket, "merge_safe", reviewed_sha=head(1))

        failure = check_shipping_gate(ticket, head=head(2))

        assert failure is not None
        assert head(2)[:12] in failure["error"]
        [queued] = ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING)
        assert f"reviewing task {queued.pk}" in failure["error"]

    def test_a_retried_ship_keeps_the_queued_review_alive(self) -> None:
        ticket = _attested_ticket(state=Ticket.State.SELF_REVIEWED)

        check_shipping_gate(ticket, head=head(2))
        check_shipping_gate(ticket, head=head(2))

        [queued] = ticket.tasks.filter(phase="reviewing")
        assert queued.status == Task.Status.PENDING

    def test_a_merge_safe_review_of_that_head_passes(self) -> None:
        ticket = _attested_ticket(state=Ticket.State.SELF_REVIEWED)
        completed_self_review(ticket, "merge_safe", reviewed_sha=head(2))

        assert check_shipping_gate(ticket, head=head(2)) is None


class TestTheHeadlessGateReadsTheCheckoutCarryingTheChange(TestCase):
    def _ticket_with_an_empty_checkout_and_a_carrier(self) -> tuple[Ticket, list[str]]:
        ticket = _attested_ticket(state=Ticket.State.SELF_REVIEWED)
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        heads = []
        for index, ahead in enumerate((0, 1)):
            checkout = root / f"checkout{index}"
            _init_repo_with_branch(checkout, branch="feature", commits_ahead=ahead)
            heads.append(run_git(checkout, "rev-parse", "HEAD"))
            WorktreeFactory(
                ticket=ticket,
                repo_path=f"org/checkout{index}",
                branch="feature",
                extra={"worktree_path": str(checkout)},
            )
        return ticket, heads

    def test_a_review_of_the_carrier_passes_without_a_head_and_queues_nothing(self) -> None:
        ticket, heads = self._ticket_with_an_empty_checkout_and_a_carrier()
        completed_self_review(ticket, "merge_safe", reviewed_sha=heads[1])

        assert check_shipping_gate(ticket) is None
        assert not ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING).exists()

    def test_a_review_of_the_empty_checkout_is_refused_and_the_carrier_review_is_queued(self) -> None:
        ticket, heads = self._ticket_with_an_empty_checkout_and_a_carrier()
        completed_self_review(ticket, "merge_safe", reviewed_sha=heads[0])

        failure = check_shipping_gate(ticket)

        assert failure is not None
        assert heads[1][:12] in failure["error"]
        [queued] = ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING)
        assert "repo=org/checkout1" in queued.execution_reason


@pytest.mark.usefixtures("readable_ship_tree", "clean_guard_rails")
class TestPrCreateOpensOnlyASelfReviewedHead(TestCase):
    def test_pr_create_refuses_before_any_push_and_queues_the_review(self) -> None:
        ticket = _shippable_ticket()
        host = _code_host()

        with _ship_externals(host) as push, _gates_pass():
            result = cast("dict[str, object]", call_command("pr", "create", str(ticket.id), sync=True))

        push.assert_not_called()
        host.create_pr.assert_not_called()
        assert result["allowed"] is False
        assert READABLE_HEAD[:12] in str(result["error"])
        assert ticket.tasks.filter(phase="reviewing", status=Task.Status.PENDING).exists()

    def test_a_dry_run_reports_the_owed_review_and_queues_nothing(self) -> None:
        ticket = _shippable_ticket()

        with _ship_externals(_code_host()) as push, _gates_pass():
            result = cast("dict[str, object]", call_command("pr", "create", str(ticket.id), dry_run=True))

        push.assert_not_called()
        assert result["allowed"] is False
        assert READABLE_HEAD[:12] in str(result["error"])
        assert not ticket.tasks.filter(phase="reviewing").exists()

    def test_pr_create_ships_a_head_with_a_merge_safe_self_review(self) -> None:
        ticket = _shippable_ticket()
        completed_self_review(ticket, "merge_safe", reviewed_sha=READABLE_HEAD)
        host = _code_host()

        with _ship_externals(host) as push, _gates_pass():
            result = cast("dict[str, object]", call_command("pr", "create", str(ticket.id), sync=True))

        push.assert_called_once()
        assert result["state"] == Ticket.State.PR_OPENED
