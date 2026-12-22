"""merge_evidence FSM gate: MERGED unreachable without real merged-SHA evidence (#4a).

Kills "believe work is done when it's not" at the FSM root. The ungated
``_advance_ticket`` walk (``ticket.py``) marked committed-and-tested-but-unpushed
tickets MERGED because ``mark_merged()`` / ``reconcile_merged()`` carried zero
evidence conditions. The gate refuses both transitions unless a keystone
``MergeAudit`` row with a real ``merged_sha`` exists OR the forge confirms the PR
merged (a fail-closed live probe — the never-wedge fallback). The FSM-integration
block is proven anti-vacuous by ``test_gate_is_load_bearing``: with the gate
neutralised the same evidence-less transition advances to MERGED.
"""

import ast
import contextlib
from collections.abc import Generator
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.core.backend_protocols import PrMergeState
from teatree.core.gates.merge_evidence_gate import (
    NoMergeEvidenceError,
    check_merge_evidence,
    forge_confirms_merged,
    has_merge_audit_evidence,
    has_merge_evidence,
    has_recorded_forge_merge,
    record_confirmed_forge_merge,
)
from teatree.core.merge.ci_rollup import CodeHostQuery
from teatree.core.modelkit import gate_registry
from teatree.core.models import MergeAudit, MergeClear, PullRequest, Ticket
from teatree.loop.mechanical import complete_ticket
from tests.factories import MergeAuditFactory, MergeClearFactory
from tests.void_merge_fixtures import MERGED_SHA, PR_URL, SLUG, landed_ticket, void_pr

_FORTY_HEX = "a" * 40


def _pr_merge_state(*, merged: bool) -> PrMergeState:
    return PrMergeState(state="MERGED" if merged else "OPEN", merge_commit_oid=_FORTY_HEX if merged else "")


def _audit_for(ticket: Ticket, *, merged_sha: str = _FORTY_HEX) -> MergeAudit:
    """A keystone-shaped MergeAudit row linked to *ticket* via its CLEAR."""
    clear = MergeClear.objects.create(
        ticket=ticket,
        pr_id=42,
        slug="souliane/teatree",
        reviewed_sha=_FORTY_HEX,
        reviewer_identity="cold-reviewer",
        gh_verify_result=MergeClear.VerifyResult.GREEN,
        blast_class=MergeClear.BlastClass.LOGIC,
    )
    return MergeAudit.objects.create(clear=clear, merged_sha=merged_sha, required_checks_status="green")


def _pr_for(ticket: Ticket) -> PullRequest:
    return PullRequest.objects.create(
        ticket=ticket,
        url="https://gitlab.com/souliane/teatree/-/merge_requests/42",
        repo="souliane/teatree",
        iid="42",
        overlay="t3-teatree",
    )


class TestHasMergeAuditEvidence(TestCase):
    def test_true_with_a_real_merged_sha(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        _audit_for(ticket)
        assert has_merge_audit_evidence(ticket) is True

    def test_false_without_any_audit_row(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        assert has_merge_audit_evidence(ticket) is False

    def test_false_for_a_blank_merged_sha(self) -> None:
        """A row whose ``merged_sha`` is blank/whitespace is NOT real evidence."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        _audit_for(ticket, merged_sha="   ")
        assert has_merge_audit_evidence(ticket) is False

    def test_false_for_another_tickets_audit(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        other = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        _audit_for(other)
        assert has_merge_audit_evidence(ticket) is False


class TestForgeConfirmsMerged(TestCase):
    def test_true_when_probe_reports_merged(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        _pr_for(ticket)
        with patch(
            "teatree.core.merge.ci_rollup.CodeHostQuery.pr_merge_state", return_value=_pr_merge_state(merged=True)
        ):
            assert forge_confirms_merged(ticket) is True

    def test_false_when_probe_reports_not_merged(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        _pr_for(ticket)
        with patch(
            "teatree.core.merge.ci_rollup.CodeHostQuery.pr_merge_state", return_value=_pr_merge_state(merged=False)
        ):
            assert forge_confirms_merged(ticket) is False

    def test_fail_closed_when_probe_raises(self) -> None:
        """An unreachable / erroring probe is inconclusive → no evidence (never mistaken for merged)."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        _pr_for(ticket)
        with patch("teatree.core.merge.ci_rollup.CodeHostQuery.pr_merge_state", side_effect=RuntimeError("forge down")):
            assert forge_confirms_merged(ticket) is False

    def test_false_without_any_pr_rows(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        assert forge_confirms_merged(ticket) is False

    def test_gitlab_pr_url_probes_gitlab_host(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        PullRequest.objects.create(
            ticket=ticket,
            url="https://gitlab.com/acme/app/-/merge_requests/7",
            repo="acme/app",
            iid="7",
            overlay="t3-teatree",
        )
        with patch(
            "teatree.core.merge.ci_rollup.CodeHostQuery.pr_merge_state",
            autospec=True,
            return_value=_pr_merge_state(merged=True),
        ) as probe:
            forge_confirms_merged(ticket)
        # The query was bound to the GitLab transport (the ``self`` the method ran on).
        assert probe.call_args.args[0].ref.host_kind == "gitlab"


class TestForgeConfirmsThroughTheTicketsOwnPr(TestCase):
    """A ticket whose own ``issue_url`` names the PR is confirmable without a row.

    The board reconcile's rule B exists precisely for the ticket that has NO
    ``PullRequest`` row — it holds a definite forge MERGED verdict for the PR the
    ticket's ``issue_url`` names. Resolving evidence only over ``PullRequest`` rows
    made that queryset empty, so the gate found no evidence and refused the very
    transition the reconcile was holding proof for.
    """

    URL = "https://gitlab.com/souliane/teatree/-/merge_requests/42"

    def test_true_when_the_probe_reports_the_tickets_own_pr_merged(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED, issue_url=self.URL)
        with patch(
            "teatree.core.merge.ci_rollup.CodeHostQuery.pr_merge_state", return_value=_pr_merge_state(merged=True)
        ):
            assert forge_confirms_merged(ticket) is True

    def test_false_when_the_probe_reports_it_not_merged(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED, issue_url=self.URL)
        with patch(
            "teatree.core.merge.ci_rollup.CodeHostQuery.pr_merge_state", return_value=_pr_merge_state(merged=False)
        ):
            assert forge_confirms_merged(ticket) is False

    def test_an_issue_url_is_never_probed_as_a_pull_request(self) -> None:
        """An ``/issues/N`` url names no PR — probing it would invent evidence."""
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            state=Ticket.State.REVIEW_REQUESTED,
            issue_url="https://gitlab.com/souliane/teatree/-/issues/42",
        )
        with patch(
            "teatree.core.merge.ci_rollup.CodeHostQuery.pr_merge_state", return_value=_pr_merge_state(merged=True)
        ) as probe:
            assert forge_confirms_merged(ticket) is False
        probe.assert_not_called()

    def test_a_ticket_with_its_own_rows_does_not_fall_back(self) -> None:
        """The rows are the evidence when they exist; the ``issue_url`` is the gap-filler."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED, issue_url=self.URL)
        _pr_for(ticket)
        with patch(
            "teatree.core.merge.ci_rollup.CodeHostQuery.pr_merge_state",
            autospec=True,
            return_value=_pr_merge_state(merged=False),
        ) as probe:
            assert forge_confirms_merged(ticket) is False
        assert probe.call_count == 1


class TestCheckMergeEvidence(TestCase):
    def test_gate_on_refuses_without_evidence(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        with pytest.raises(NoMergeEvidenceError) as exc:
            check_merge_evidence(ticket)
        assert "no merged-SHA evidence" in str(exc.value)
        assert "Resolve the missing evidence and retry" in str(exc.value)

    def test_gate_on_passes_with_a_keystone_merge_audit(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        _audit_for(ticket)
        check_merge_evidence(ticket)  # no raise

    def test_gate_on_passes_when_the_forge_confirms_merged(self) -> None:
        """Never-wedge: a genuinely-merged PR with no MergeAudit row still passes."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        _pr_for(ticket)
        with (
            patch(
                "teatree.core.merge.ci_rollup.CodeHostQuery.pr_merge_state", return_value=_pr_merge_state(merged=True)
            ),
        ):
            check_merge_evidence(ticket)  # no raise

    def test_gate_on_fail_closed_when_probe_raises_and_no_audit(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        _pr_for(ticket)
        with (
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.pr_merge_state", side_effect=RuntimeError("forge down")),
            pytest.raises(NoMergeEvidenceError),
        ):
            check_merge_evidence(ticket)

    def test_has_merge_evidence_is_audit_or_forge(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        assert has_merge_evidence(ticket) is False
        _audit_for(ticket)
        assert has_merge_evidence(ticket) is True


class TestMergeEvidenceFsmGate(TestCase):
    """The anti-vacuity core: a terminal transition without a MergeAudit MUST refuse."""

    def test_mark_merged_refused_without_evidence(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        with pytest.raises(NoMergeEvidenceError):
            ticket.mark_merged()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED  # the transition did NOT advance

    def test_reconcile_merged_refused_without_evidence(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.WORK_STARTED)
        with pytest.raises(NoMergeEvidenceError):
            ticket.reconcile_merged()
        assert ticket.state == Ticket.State.WORK_STARTED

    def test_reconcile_merged_allowed_with_a_merge_audit(self) -> None:
        """The keystone shape: a MergeAudit written before reconcile → MERGED reached."""
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.WORK_STARTED)
        _audit_for(ticket)
        with self.captureOnCommitCallbacks(execute=False):
            ticket.reconcile_merged()
            ticket.save()
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED

    def test_mark_merged_allowed_when_forge_confirms_merged(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        _pr_for(ticket)
        with (
            patch(
                "teatree.core.merge.ci_rollup.CodeHostQuery.pr_merge_state", return_value=_pr_merge_state(merged=True)
            ),
            self.captureOnCommitCallbacks(execute=False),
        ):
            ticket.mark_merged()
            ticket.save()
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED

    def test_gate_is_load_bearing(self) -> None:
        """Anti-vacuity: with the gate neutralised, the same evidence-less MERGED advances.

        If this passes while ``test_mark_merged_refused_without_evidence`` also
        passes, the gate is genuinely the thing blocking believe-done-not-done.
        """
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        neutralised = {**gate_registry._REGISTRY, ("gate", "merge_evidence"): lambda _ticket: None}
        with (
            patch.object(gate_registry, "_REGISTRY", neutralised),
            self.captureOnCommitCallbacks(execute=False),
        ):
            ticket.mark_merged()
            ticket.save()
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED


class TestOneMergedPrOfSeveral(TestCase):
    def test_issue_closed_by_one_merged_pr_leaves_the_ticket_open_while_another_pr_is_open(self) -> None:
        ticket = Ticket.objects.create(
            overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED, issue_url="https://gitlab.com/o/r/-/issues/1"
        )
        merged = _pr_for(ticket)
        PullRequest.objects.create(
            ticket=ticket,
            url="https://gitlab.com/souliane/other/-/merge_requests/7",
            repo="souliane/other",
            iid="7",
            overlay="t3-teatree",
            state=PullRequest.State.APPROVED,
        )

        def forge(query: CodeHostQuery) -> PrMergeState:
            return _pr_merge_state(merged=query.ref.slug == merged.repo)

        with patch.object(CodeHostQuery, "pr_merge_state", autospec=True, side_effect=forge):
            complete_ticket({"ticket_id": ticket.pk})

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert "forge_merge_evidence" not in (ticket.extra or {})


class TestRegistration(TestCase):
    def test_merge_evidence_gate_is_registered(self) -> None:
        assert gate_registry.get_gate("merge_evidence") is check_merge_evidence


class TestVoidedMergeEvidence(TestCase):
    """After a void every evidence source naming that PR stops counting; another PR still does."""

    def setUp(self) -> None:
        super().setUp()
        self.ticket = landed_ticket()
        void_pr()
        self.ticket.refresh_from_db()

    @staticmethod
    @contextlib.contextmanager
    def _live(sha: str = MERGED_SHA) -> Generator[MagicMock]:
        with patch(
            "teatree.core.merge.ci_rollup.CodeHostQuery.pr_merge_state",
            return_value=PrMergeState(state="MERGED", merge_commit_oid=sha),
        ) as probe:
            yield probe

    def test_the_keystone_audit_for_the_voided_pr_no_longer_counts(self) -> None:
        clear = MergeClearFactory(ticket=self.ticket, slug="a-workstream", pr_id=41)
        MergeAuditFactory(clear=clear, merged_sha=MERGED_SHA, repo_slug=SLUG)
        assert MergeAudit.objects.filter(clear__ticket=self.ticket, merged_sha=MERGED_SHA).count() == 2

        assert has_merge_audit_evidence(self.ticket) is False

    def test_the_recorded_forge_evidence_for_the_voided_pr_no_longer_counts(self) -> None:
        self.ticket.merge_extra(
            set_keys={"forge_merge_evidence": {"slug": SLUG, "pr_id": 41, "merged_sha": MERGED_SHA}}
        )

        assert has_recorded_forge_merge(self.ticket) is False

    def test_a_live_forge_reporting_the_voided_pr_merged_proves_nothing_and_writes_nothing(self) -> None:
        with self._live() as probe:
            assert forge_confirms_merged(self.ticket) is False
            assert record_confirmed_forge_merge(self.ticket) is False

        probe.assert_not_called()
        self.ticket.refresh_from_db()
        assert "forge_merge_evidence" not in self.ticket.extra
        assert PullRequest.objects.get(url=PR_URL).state == PullRequest.State.CLOSED

    def test_every_source_together_still_refuses_merged(self) -> None:
        self.ticket.merge_extra(
            set_keys={"forge_merge_evidence": {"slug": SLUG, "pr_id": 41, "merged_sha": MERGED_SHA}}
        )

        with self._live(), pytest.raises(NoMergeEvidenceError):
            check_merge_evidence(self.ticket)

    def test_a_different_pr_merged_at_a_different_sha_still_counts(self) -> None:
        other_sha = "9" * 40
        clear = MergeClear.objects.create(
            ticket=self.ticket,
            pr_id=42,
            slug=SLUG,
            reviewed_sha="8" * 40,
            reviewer_identity="cold-reviewer-42",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.LOGIC,
        )
        MergeAudit.objects.create(clear=clear, merged_sha=other_sha, required_checks_status="green", repo_slug=SLUG)

        check_merge_evidence(self.ticket)


class TestAClosedTicketIsConfirmedThroughItsCarrier(TestCase):
    """The merged request that carries a closed one's head is the ticket's merge evidence."""

    CARRIER = f"https://gitlab.com/{SLUG}/-/merge_requests/77"

    def _closed_only_ticket(self, *, carried_by: str = "") -> Ticket:
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            state=Ticket.State.REVIEW_REQUESTED,
            extra={"carried_by": carried_by} if carried_by else {},
        )
        PullRequest.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            url=f"https://gitlab.com/{SLUG}/-/merge_requests/42",
            repo=SLUG,
            iid="42",
            state=PullRequest.State.CLOSED,
        )
        return ticket

    @staticmethod
    def _forge(*, carrier_merged: bool) -> "contextlib.AbstractContextManager[MagicMock]":
        return patch(
            "teatree.core.merge.ci_rollup.CodeHostQuery.pr_merge_state",
            autospec=True,
            side_effect=lambda query: _pr_merge_state(merged=carrier_merged and query.ref.pr_id == 77),
        )

    def test_a_merged_carrier_is_evidence_and_is_recorded_as_the_merge(self) -> None:
        ticket = self._closed_only_ticket(carried_by=self.CARRIER)

        with self._forge(carrier_merged=True):
            assert has_merge_evidence(ticket) is True
            assert record_confirmed_forge_merge(ticket) is True

        assert ticket.extra["forge_merge_evidence"] == {
            "slug": SLUG,
            "pr_id": 77,
            "merged_sha": _FORTY_HEX,
            "host": "gitlab.com",
        }
        assert has_recorded_forge_merge(ticket) is True

    def test_a_carrier_the_forge_does_not_call_merged_is_no_evidence(self) -> None:
        ticket = self._closed_only_ticket(carried_by=self.CARRIER)

        with self._forge(carrier_merged=False):
            assert has_merge_evidence(ticket) is False

    def test_a_voided_carrier_is_no_evidence(self) -> None:
        landed_ticket(pr_url=self.CARRIER)
        void_pr(self.CARRIER)
        ticket = self._closed_only_ticket(carried_by=self.CARRIER)

        with self._forge(carrier_merged=True):
            assert has_merge_evidence(ticket) is False


_SRC = Path(__file__).resolve().parents[3] / "src" / "teatree"
_PER_TICKET_KEYS = frozenset({"clear__ticket", "clear__ticket_id"})


def _filters_merge_audits_per_ticket(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "filter"
        and isinstance(node.func.value, ast.Attribute)
        and isinstance(node.func.value.value, ast.Name)
        and node.func.value.value.id == "MergeAudit"
        and any(keyword.arg in _PER_TICKET_KEYS for keyword in node.keywords)
    )


def _reads_merged_sha(tree: ast.Module) -> bool:
    return any(
        (isinstance(node, ast.Attribute) and node.attr == "merged_sha")
        or (isinstance(node, ast.Constant) and node.value == "merged_sha")
        for node in ast.walk(tree)
    )


def ticket_merged_sha_readers(src: Path) -> set[str]:
    readers = set()
    for path in sorted(src.rglob("*.py")):
        tree = ast.parse(path.read_text())
        if _reads_merged_sha(tree) and any(_filters_merge_audits_per_ticket(node) for node in ast.walk(tree)):
            readers.add(str(path.relative_to(src)))
    return readers


def test_merge_evidence_gate_is_the_one_reader_of_a_tickets_merged_sha() -> None:
    assert ticket_merged_sha_readers(_SRC) == {"core/gates/merge_evidence_gate.py"}
