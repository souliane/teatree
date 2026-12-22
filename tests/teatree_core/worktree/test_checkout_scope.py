"""Which recorded path may stand for one run's checkout — the predicate the exit cleanup, doctor and repair share."""

from pathlib import Path

import pytest
from django.test import TestCase

from teatree.core.worktree.checkout_scope import checkout_scope_refusal, container_path_reason, run_scope_reason
from tests.factories import TicketFactory, WorktreeFactory


@pytest.mark.parametrize("path", [Path(), Path("relative/checkout")])
def test_an_empty_or_relative_path_is_never_a_checkout(path: Path) -> None:
    assert "not an absolute path" in container_path_reason(path)


def test_the_callers_working_directory_is_refused_only_for_the_process_scan(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    caller = tmp_path.resolve() / "worker"
    caller.mkdir()
    monkeypatch.chdir(caller)

    assert container_path_reason(caller) == ""
    assert "the caller's working directory" in run_scope_reason(caller)


class CheckoutScopeRefusalTests(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.root = Path.home().resolve() / "workspace" / "t3-workspaces" / "overlay"
        self.ticket = TicketFactory()

    def test_a_ticket_dir_holding_another_tickets_checkout_is_refused(self) -> None:
        WorktreeFactory(extra={"worktree_path": str(self.root / "b" / "repo")})

        assert "registered for ticket" in checkout_scope_refusal(self.root, ticket_id=self.ticket.pk)

    def test_two_rows_of_one_ticket_recording_one_checkout_still_scan_it(self) -> None:
        checkout = self.root / "a" / "repo"
        WorktreeFactory(ticket=self.ticket, extra={"worktree_path": str(checkout)})
        WorktreeFactory(ticket=self.ticket, extra={"worktree_path": str(checkout)})

        assert checkout_scope_refusal(checkout, ticket_id=self.ticket.pk) == ""

    def test_a_checkout_another_ticket_also_records_is_refused(self) -> None:
        checkout = self.root / "a" / "repo"
        WorktreeFactory(extra={"worktree_path": str(checkout)})

        assert "registered for ticket" in checkout_scope_refusal(checkout, ticket_id=self.ticket.pk)
