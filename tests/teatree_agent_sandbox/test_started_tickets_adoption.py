"""A checkout a run made by hand is recorded as its ticket's worktree row around every run of the ticket."""

import ast
import tempfile
from pathlib import Path
from unittest.mock import patch

from django.test import TestCase

from teatree.agent_sandbox import run_context, slot_tests
from teatree.agents.phase_handoff import delivered_phase_handoff
from teatree.core.models import Session, Task, Ticket, Worktree
from tests._shipping_kit import Checkouts, reviewed

SRC = Path(__file__).resolve().parents[2] / "src"
ROW_CREATORS = frozenset({"create", "get_or_create", "update_or_create", "bulk_create"})
# Each file is the one home of rows for its own kind of checkout; a new file here is a second home.
ROW_HOMES = frozenset(
    {
        "teatree/core/provision/worktree_adopt.py",
        "teatree/core/runners/provision_disposal.py",
        "teatree/core/intake/resolve.py",
        "teatree/core/task_parts/split.py",
        "teatree/started_tickets/pr_chain.py",
        "teatree/eval/regression_corpus_predicates.py",
    }
)


def _run(ticket: Ticket, phase: str) -> Task:
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    return Task.objects.create(ticket=ticket, session=session, phase=phase, status=Task.Status.PENDING)


class TestAHandMadeCheckout(TestCase):
    def setUp(self) -> None:
        self.checkouts = Checkouts(Path(self.enterContext(tempfile.TemporaryDirectory())).resolve())
        self.enterContext(patch("teatree.started_tickets.workspace.worktree_root", return_value=self.checkouts.root))

    def _hand_made(self, ticket: Ticket) -> Path:
        number = ticket.ticket_number
        return self.checkouts.cut(f"{number}-factory-smoke-test", f"{number}-smoke", ahead=True)

    def test_is_recorded_once_when_a_run_of_its_ticket_starts_and_a_second_run_changes_nothing(self) -> None:
        ticket = reviewed(831, state=Ticket.State.CODED)
        path = self._hand_made(ticket)

        with delivered_phase_handoff(_run(ticket, "testing")):
            [first] = Worktree.objects.filter(ticket=ticket)
        ticket.tasks.update(status=Task.Status.COMPLETED)
        with delivered_phase_handoff(_run(ticket, "testing")):
            pass

        [again] = Worktree.objects.all()
        assert (again.pk, again.repo_path, again.branch, again.worktree_path) == (
            first.pk,
            "example-factory",
            "831-smoke",
            str(path),
        )

    def test_made_during_the_coding_run_is_in_the_testing_run_snapshot_with_its_database(self) -> None:
        ticket = reviewed(832, state=Ticket.State.PLAN_RECORDED)

        with delivered_phase_handoff(_run(ticket, "coding")):
            path = self._hand_made(ticket)
        snapshot = run_context.write_run_context(self.checkouts.base / "runs", Ticket.objects.get(pk=ticket.pk))

        checkout = slot_tests.checkout_here({slot_tests.RUN_CONTEXT_SETTING: str(snapshot)}, path)
        assert checkout.path == path
        assert checkout.db_name

    def test_a_review_of_its_ticket_sees_work_to_ship_instead_of_holding_for_a_missing_row(self) -> None:
        ticket = reviewed(833)
        self._hand_made(ticket)

        with delivered_phase_handoff(_run(ticket, "reviewing")):
            assert Ticket.objects.get(pk=ticket.pk).has_shippable_diff()


def _creates_row(node: ast.AST) -> bool:
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        owner = node.func.value
        if isinstance(owner, ast.Name) and owner.id == "worktree" and node.func.attr == "save":
            return any(keyword.arg == "force_insert" for keyword in node.keywords)
    return (
        isinstance(node, ast.Attribute)
        and node.attr in ROW_CREATORS
        and isinstance(node.value, ast.Attribute)
        and node.value.attr == "objects"
        and isinstance(node.value.value, ast.Name)
        and node.value.value.id == "Worktree"
    )


def test_worktree_rows_are_created_only_in_their_homes() -> None:
    creators = {
        path.relative_to(SRC).as_posix()
        for path in SRC.rglob("*.py")
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if _creates_row(node)
    }

    assert creators == ROW_HOMES
