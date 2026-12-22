"""A manual testing visit counts only a passing `run tests` of the checkout at its current head."""

import sys
from pathlib import Path
from tempfile import TemporaryDirectory

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.models import Ticket
from teatree.types import RunCommand
from tests._git_repo import run_git
from tests.teatree_core.conftest import linked_test_checkout, record_test_run_for_test, run_tests_for_test

_PASSING = [sys.executable, "-c", "assert True"]
_MOVE_HEAD = ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "commit", "--allow-empty", "-qm", "moved"]
_MOVES_HEAD = [sys.executable, "-c", f"import subprocess; subprocess.run({_MOVE_HEAD!r}, check=True)"]


class TestManualTestingEvidence(TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.CODED)

    def _testing_visit_refused(self) -> bool:
        try:
            call_command("lifecycle", "visit-phase", str(self.ticket.pk), "testing", agent_id="tester")
        except SystemExit as refusal:
            return refusal.code == 1
        return False

    def test_a_failing_rerun_at_the_same_head_withdraws_the_earlier_pass(self) -> None:
        checkout = record_test_run_for_test(self.ticket, self.root)

        with pytest.raises(SystemExit):
            run_tests_for_test(checkout, [sys.executable, "-c", "raise SystemExit(3)"])

        assert self._testing_visit_refused()

    def test_a_command_run_outside_the_checkout_is_no_evidence(self) -> None:
        checkout = linked_test_checkout(self.ticket, self.root)
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()

        assert run_tests_for_test(checkout, RunCommand(args=_PASSING, cwd=elsewhere)) == "Tests completed."

        assert self._testing_visit_refused()

    def test_a_run_during_which_the_head_moved_is_no_evidence_for_either_head(self) -> None:
        checkout = linked_test_checkout(self.ticket, self.root)

        assert run_tests_for_test(checkout, _MOVES_HEAD) == "Tests completed."
        run_git(checkout, "reset", "-q", "--hard", "HEAD~1")

        assert self._testing_visit_refused()
