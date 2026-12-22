"""``Ticket.advance_to_delivered`` — the single transactional post-ship walk.

Owns the ``pr_opened → review_requested → merged → retro_recorded`` FSM walk that both the
``sync-completions`` sweep and the loop's mechanical ``complete_ticket`` share.
Each step commits in its own ``atomic()``; a mid-chain gate/FSM refusal stops
the walk and is reported in the returned ``AdvanceResult`` — never raised.
"""

import ast
from pathlib import Path

import pytest
from django.test import TestCase

import teatree
from teatree.core.models import Ticket
from teatree.core.models.ticket_state_sets import AdvanceResult
from tests.factories import MergeAuditFactory


class TestAdvanceToDelivered(TestCase):
    def test_merged_ticket_walks_to_retrospected(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://x/1", state=Ticket.State.MERGED)

        result = ticket.advance_to_delivered()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.RETRO_RECORDED
        assert result == AdvanceResult(from_state="merged", to_state="retro_recorded")
        assert result.advanced
        assert not result.refused

    def test_shipped_ticket_walks_all_ungated_steps(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://x/2", state=Ticket.State.PR_OPENED)
        MergeAuditFactory(clear__ticket=ticket)

        result = ticket.advance_to_delivered()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.RETRO_RECORDED
        assert result.from_state == "pr_opened"
        assert result.to_state == "retro_recorded"
        assert not result.refused

    def test_mid_chain_refusal_reports_persisted_partial_state(self) -> None:
        # The merge-evidence gate refuses ``mark_merged`` for an evidence-less ticket.
        ticket = Ticket.objects.create(overlay="test", issue_url="https://x/3", state=Ticket.State.PR_OPENED)

        result = ticket.advance_to_delivered()

        ticket.refresh_from_db()
        # request_review committed in its own atomic step; mark_merged rolled back.
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert result.from_state == "pr_opened"
        assert result.to_state == "review_requested"
        assert result.refused
        assert result.error is not None
        assert "merged-SHA evidence" in result.error

    def test_non_completable_state_is_a_noop(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://x/4", state=Ticket.State.SCOPED)

        result = ticket.advance_to_delivered()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SCOPED
        assert result == AdvanceResult(from_state="scoped", to_state="scoped")
        assert not result.advanced
        assert not result.refused


class TestStateRetreatOrder(TestCase):
    def test_ladder_matches_the_declared_state_order(self) -> None:
        expected = (
            Ticket.State.NOT_STARTED,
            Ticket.State.SCOPED,
            Ticket.State.WORK_STARTED,
            Ticket.State.PLAN_RECORDED,
            Ticket.State.CODED,
            Ticket.State.TESTED,
            Ticket.State.SELF_REVIEWED,
            Ticket.State.PR_OPENED,
            Ticket.State.REVIEW_REQUESTED,
            Ticket.State.MERGED,
            Ticket.State.RETRO_RECORDED,
            Ticket.State.DELIVERED,
        )
        assert tuple(state for state in Ticket.State.values if state not in Ticket.off_ladder_states()) == expected

    def test_only_earlier_on_ladder_targets_are_retreats(self) -> None:
        assert Ticket.state_retreats(Ticket.State.CODED, Ticket.State.WORK_STARTED)
        assert Ticket.state_retreats(Ticket.State.TESTED, Ticket.State.CODED)
        assert not Ticket.state_retreats(Ticket.State.WORK_STARTED, Ticket.State.CODED)
        assert not Ticket.state_retreats(Ticket.State.CODED, Ticket.State.CODED)
        for terminal in (Ticket.State.IGNORED, Ticket.State.REVIEW_DELIVERED):
            assert not Ticket.state_retreats(terminal, Ticket.State.NOT_STARTED)
            assert not Ticket.state_retreats(Ticket.State.CODED, terminal)
        assert not Ticket.state_retreats("retired_state", Ticket.State.NOT_STARTED)


_SRC = Path(teatree.__file__).parent

CLEANUP_DECIDERS = (
    "core/tasks.py",
    "core/worktree/worktree_done.py",
    "core/cleanup/removal_proof.py",
    "core/work_disposition/facts.py",
    "loop/done_worktree_slice.py",
    "cleanup_proof/removal_verdict.py",
)

_SECOND_HOMES = {"marker_release_states", "_DONE_TICKET_STATES"}


def _names(tree: ast.AST) -> set[str]:
    return {
        node.attr if isinstance(node, ast.Attribute) else node.id
        for node in ast.walk(tree)
        if isinstance(node, ast.Attribute | ast.Name)
    }


def _hand_written_state_sets(tree: ast.AST) -> list[int]:
    def is_state(element: ast.expr) -> bool:
        return isinstance(element, ast.Attribute) and ast.unparse(element.value).endswith("State")

    return [
        node.lineno
        for node in ast.walk(tree)
        if isinstance(node, ast.Set | ast.List | ast.Tuple) and sum(map(is_state, node.elts)) >= 2
    ]


@pytest.mark.parametrize("module", CLEANUP_DECIDERS)
def test_the_cleanup_decider_reads_the_one_finished_set(module: str) -> None:
    tree = ast.parse((_SRC / module).read_text(encoding="utf-8"))
    names = _names(tree)

    assert "finished_states" in names, f"{module} must decide 'finished' through Ticket.finished_states()"
    assert not names & _SECOND_HOMES, f"{module} uses a second terminal set: {sorted(names & _SECOND_HOMES)}"
    assert not _hand_written_state_sets(tree), f"{module} hand-writes a state set at {_hand_written_state_sets(tree)}"
