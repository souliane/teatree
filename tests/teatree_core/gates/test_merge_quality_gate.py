"""The merge-quality critic gate: clean+tested-enough as a real MERGE gate.

The two ``transition="merge"`` LLM items (``test_value`` + ``cleanliness``) are
judged by the async critic (mocked here as a recorded ``CriticVerdict``, exactly
like the mark_delivered semantic-item tests) and the gate is the DETERMINISTIC
row-check over that verdict. Anti-vacuity, both directions, one line each:

- a VACUOUS test -> ``test_value`` FAIL verdict -> refuse + finding.
- a genuinely-valuable non-redundant test -> ``test_value`` PASS -> merges.
- a BLOATED redundant test set -> ``test_value`` FAIL -> refuses.
- a non-clean change -> ``cleanliness`` FAIL -> refuses + finding.
- ``execute_bound_merge`` REFUSES a directive keystone with no clean verdict at the
    shipped head .
- the merge items are keyed to ``merge`` — they never fire at ``mark_delivered``.

Ordinary and directive tickets both require a verdict. An absent verdict arms the
critic, so the gate is satisfiable.
"""

import contextlib
import tempfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.core.gates.critic_gate import record_returned_critic_verdict
from teatree.core.gates.merge_critic_arm import arm_for_recorded_review
from teatree.core.gates.merge_quality_gate import (
    MergeAwaitingCriticError,
    MergeQualityVerdictError,
    assert_merge_quality_verdict,
    build_merge_quality_contract,
    check_merge_quality_verdict,
    is_directive_ticket,
    linked_directive,
    ratified_test_strategy,
)
from teatree.core.merge import MergePreconditionError, merge_ticket_pr
from teatree.core.models import (
    CriticDispatch,
    CriticFinding,
    CriticVerdict,
    Directive,
    MergeAudit,
    MergeClear,
    PlanArtifact,
    PullRequest,
    Session,
    Task,
    Ticket,
)
from teatree.core.models.mechanism_sketch import MechanismSketch
from teatree.core.models.plan_adequacy import all_negated_adequacy
from teatree.core.models.review_verdict import ReviewVerdict
from teatree.core.on_behalf_gate_recorded import OnBehalfPostBlockedError
from teatree.core.review.nit_lane import NitPoint, nit_point_marker
from teatree.loop.scanners.pr_sweep import PrSweepScanner
from teatree.loop.scanners.pr_sweep_adapters import CallCommandMergeKeystone, NullMergeNotifier
from teatree.quality.brief_constraints import ConstraintViolation
from tests._declared_repos import declaring, entry
from tests._git_repo import make_git_repo, run_git
from tests._gitlab_merge_stub import GitLabApiStub, patch_gitlab
from tests.factories import waive_rubric
from tests.teatree_core._critic_claims import NON_HARNESS_ERROR, saturate_merge_claim
from tests.teatree_loop.test_pr_sweep_scanner import FakePrApiClient, _open_pr

_FORTY_HEX = "a" * 40
_OTHER_HEX = "b" * 40


def _sketch() -> MechanismSketch:
    return MechanismSketch(
        kind="setting_policy_gate",
        setting_key="review_auto_daily_cap",
        setting_type="int",
        neutral_default=0,
        policy_chokepoint="src/teatree/core/gates/pr_budget_gate.py::check_pr_budget",
        activation_scope="example-overlay",
        activation_value=1,
        rejected_alternatives=("an overlay-local hook — fails the N=2 litmus",),
        acceptance_tests=("tests/teatree_core/gates/test_pr_budget_gate.py::TestBudget::test_refused",),
    )


def _directive_ticket(*, with_sketch: bool = True, link: str = "fk") -> Ticket:
    """A ticket implementing a directive — linked by the reverse FK or ``extra['directive_id']``."""
    ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
    directive = Directive.objects.capture("max 1 open PR per repo per ticket", source=Directive.Source.CLI)
    if with_sketch:
        directive.mechanism_sketch = _sketch().to_dict()
        directive.save(update_fields=["mechanism_sketch"])
    if link == "fk":
        directive.ticket = ticket
        directive.save(update_fields=["ticket"])
    else:
        ticket.extra = {"directive_id": directive.pk}
        ticket.save(update_fields=["extra"])
    return ticket


def _ordinary_ticket() -> Ticket:
    return Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)


def _record_merge_verdict(ticket: Ticket, *, items: list[dict], head_sha: str = _FORTY_HEX) -> CriticVerdict:
    return CriticVerdict.record_from_envelope(
        ticket=ticket,
        transition="merge",
        head_sha=head_sha,
        envelope={"grader_identity": "critic-agent-7", "items": items},
    )


def _pass(slug: str) -> dict:
    return {"slug": slug, "status": "pass", "citation": f"inspected {slug}, clean at test_x.py::t"}


def _fail(slug: str, citation: str) -> dict:
    return {"slug": slug, "status": "fail", "citation": citation}


def _clean_verdict_items() -> list[dict]:
    return [_pass("test_value"), _pass("cleanliness")]


class TestDirectiveDetection(TestCase):
    def test_detected_via_reverse_fk(self) -> None:
        ticket = _directive_ticket(link="fk")
        assert is_directive_ticket(ticket)
        assert linked_directive(ticket) is not None

    def test_detected_via_extra_directive_id(self) -> None:
        ticket = _directive_ticket(link="extra")
        assert is_directive_ticket(ticket)

    def test_ordinary_ticket_is_not_directive(self) -> None:
        assert not is_directive_ticket(_ordinary_ticket())


class TestVerdictGate(TestCase):
    """The fail-closed row-check — no verdict / any unmet item refuses; a clean verdict passes."""

    def _constraint_ticket(self, *, task_text: str, start_sha: str) -> Ticket:
        ticket = _ordinary_ticket()
        _record_merge_verdict(ticket, items=_clean_verdict_items())
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket),
            phase="coding",
            status=Task.Status.COMPLETED,
            execution_reason=task_text,
        )
        ticket.merge_extra(merge_into_dicts={"brief_start_heads": {str(task.pk): start_sha}})
        return ticket

    def test_quoted_other_issue_constraint_does_not_block_a_planned_setting(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = make_git_repo(Path(raw))
            source = repo / "src/teatree/config/settings.py"
            source.parent.mkdir(parents=True)
            source.write_text("class AppSettings:\n    old: int = 1\n")
            run_git(repo, "add", ".")
            run_git(repo, "commit", "-qm", "baseline")
            base = run_git(repo, "rev-parse", "HEAD")
            source.write_text("class AppSettings:\n    old: int = 1\n    new: int = 2\n")
            ticket = self._constraint_ticket(
                task_text='Issue #42 says "No new setting"; add it here.',
                start_sha=base,
            )
            with (
                patch(
                    "teatree.core.gates.merge_quality_gate.latest_plan_artifact",
                    return_value=SimpleNamespace(plan_text="Add a new setting."),
                ),
                patch("teatree.core.gates.merge_quality_gate.dispatch_worktree_path", return_value=str(repo)),
                patch("teatree.core.gates.merge_quality_gate.resolve_target_branch", return_value=base),
            ):
                check_merge_quality_verdict(ticket, _FORTY_HEX)

    def test_own_task_constraint_still_blocks_a_new_setting(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = make_git_repo(Path(raw))
            source = repo / "src/teatree/config/settings.py"
            source.parent.mkdir(parents=True)
            source.write_text("class AppSettings:\n    old: int = 1\n")
            run_git(repo, "add", ".")
            run_git(repo, "commit", "-qm", "baseline")
            base = run_git(repo, "rev-parse", "HEAD")
            source.write_text("class AppSettings:\n    old: int = 1\n    new: int = 2\n")
            ticket = self._constraint_ticket(task_text="No new setting.", start_sha=base)
            with (
                patch(
                    "teatree.core.gates.merge_quality_gate.latest_plan_artifact",
                    return_value=SimpleNamespace(plan_text="Add a new setting."),
                ),
                patch("teatree.core.gates.merge_quality_gate.dispatch_worktree_path", return_value=str(repo)),
                patch("teatree.core.gates.merge_quality_gate.resolve_target_branch", return_value=base),
                pytest.raises(MergeQualityVerdictError, match="brief constraint failed"),
            ):
                check_merge_quality_verdict(ticket, _FORTY_HEX)

    def test_other_repo_brief_start_uses_target_branch_as_conservative_baseline(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = make_git_repo(Path(raw))
            source = repo / "src/teatree/config/settings.py"
            source.parent.mkdir(parents=True)
            source.write_text("class AppSettings:\n    old: int = 1\n")
            run_git(repo, "add", ".")
            run_git(repo, "commit", "-qm", "baseline")
            base = run_git(repo, "rev-parse", "HEAD")
            source.write_text("class AppSettings:\n    old: int = 1\n    new: int = 2\n")
            ticket = self._constraint_ticket(task_text="No new setting.", start_sha="f" * 40)
            with (
                patch("teatree.core.gates.merge_quality_gate.latest_plan_artifact", return_value=None),
                patch("teatree.core.gates.merge_quality_gate.dispatch_worktree_path", return_value=str(repo)),
                patch("teatree.core.gates.merge_quality_gate.resolve_target_branch", return_value=base),
                pytest.raises(MergeQualityVerdictError, match="brief constraint failed"),
            ):
                check_merge_quality_verdict(ticket, _FORTY_HEX)

    def test_prior_planned_migration_does_not_violate_later_round_limit(self) -> None:
        with tempfile.TemporaryDirectory() as raw:
            repo = make_git_repo(Path(raw))
            base = run_git(repo, "rev-parse", "HEAD")
            migration = repo / "src/teatree/core/migrations/0002_prior.py"
            migration.parent.mkdir(parents=True)
            migration.write_text("# prior migration\n")
            run_git(repo, "add", ".")
            run_git(repo, "commit", "-qm", "prior migration")
            round_start = run_git(repo, "rev-parse", "HEAD")
            (repo / "README.md").write_text("later round\n")
            ticket = self._constraint_ticket(task_text="No migration this round.", start_sha=round_start)
            with (
                patch(
                    "teatree.core.gates.merge_quality_gate.latest_plan_artifact",
                    return_value=SimpleNamespace(plan_text="Add a migration."),
                ),
                patch("teatree.core.gates.merge_quality_gate.dispatch_worktree_path", return_value=str(repo)),
                patch("teatree.core.gates.merge_quality_gate.resolve_target_branch", return_value=base),
            ):
                check_merge_quality_verdict(ticket, _FORTY_HEX)
                later = repo / "src/teatree/core/migrations/0003_later.py"
                later.write_text("# later migration\n")
                run_git(repo, "add", "src/teatree/core/migrations/0003_later.py")
                with pytest.raises(MergeQualityVerdictError, match=r"migration changed: .*0003_later\.py"):
                    check_merge_quality_verdict(ticket, _FORTY_HEX)

    def test_merge_rechecks_brief_constraints_after_the_push_gate(self) -> None:
        ticket = _ordinary_ticket()
        _record_merge_verdict(ticket, items=_clean_verdict_items())
        with (
            patch(
                "teatree.core.gates.merge_quality_gate.latest_plan_artifact",
                return_value=SimpleNamespace(plan_text="No migration."),
            ),
            patch("teatree.core.gates.merge_quality_gate.dispatch_worktree_path", return_value="/tmp/review"),
            patch(
                "teatree.core.gates.merge_quality_gate.run_brief_constraints",
                return_value=(
                    ConstraintViolation("no_migration", "src/teatree/core/migrations/0001.py", "migration changed"),
                ),
            ),
            pytest.raises(MergeQualityVerdictError, match="brief constraint"),
        ):
            check_merge_quality_verdict(ticket, _FORTY_HEX)

    def test_brief_constraints_use_the_ticket_target_branch(self) -> None:
        ticket = _ordinary_ticket()
        _record_merge_verdict(ticket, items=_clean_verdict_items())
        with (
            patch(
                "teatree.core.gates.merge_quality_gate.latest_plan_artifact",
                return_value=SimpleNamespace(plan_text="No migration."),
            ),
            patch("teatree.core.gates.merge_quality_gate.dispatch_worktree_path", return_value="/tmp/review"),
            patch(
                "teatree.core.gates.merge_quality_gate.resolve_target_branch", return_value="origin/release"
            ) as target,
            patch("teatree.core.gates.merge_quality_gate.run_brief_constraints", return_value=()) as run,
        ):
            check_merge_quality_verdict(ticket, _FORTY_HEX)
        target.assert_called_once_with(ticket, "/tmp/review")
        assert run.call_args.kwargs["base_ref"] == "origin/release"

    def test_missing_verdict_names_quiescing_worker_and_recovery(self) -> None:
        ticket = _ordinary_ticket()
        with (
            patch("teatree.config.resolution.worker_is_quiescing", return_value=True),
            pytest.raises(MergeQualityVerdictError, match="worker is quiescing; resume worker admission"),
        ):
            check_merge_quality_verdict(ticket, _FORTY_HEX)

    def test_missing_verdict_names_stopped_worker_and_recovery(self) -> None:
        ticket = _ordinary_ticket()
        with (
            patch("teatree.config.resolution.worker_is_quiescing", return_value=False),
            patch("teatree.core.gates.merge_quality_gate.flock_is_held", return_value=False),
            pytest.raises(MergeQualityVerdictError, match="worker is stopped; start the worker"),
        ):
            check_merge_quality_verdict(ticket, _FORTY_HEX)

    @pytest.mark.real_start_gate
    def test_a_critic_the_start_gate_refuses_is_named_and_never_reported_as_armed(self) -> None:
        review = Ticket.objects.create(
            overlay="t3-teatree", role=Ticket.Role.REVIEWER, issue_url="https://gitlab.com/team/repo/-/merge_requests/9"
        )
        with (
            patch("teatree.config.resolution.worker_is_quiescing", return_value=False),
            patch("teatree.core.gates.merge_quality_gate.flock_is_held", return_value=True),
            pytest.raises(MergeQualityVerdictError) as refused,
        ):
            check_merge_quality_verdict(review, _FORTY_HEX)

        assert "No critic was armed: ticket" in str(refused.value)
        assert "has been armed" not in str(refused.value)
        assert not CriticDispatch.objects.exists()

    def test_a_critic_that_could_not_be_queued_is_never_reported_as_armed(self) -> None:
        ticket = _ordinary_ticket()
        with (
            patch("teatree.config.resolution.worker_is_quiescing", return_value=False),
            patch("teatree.core.gates.merge_quality_gate.flock_is_held", return_value=True),
            patch.object(CriticDispatch, "enqueue", side_effect=RuntimeError("queue down")),
            pytest.raises(MergeQualityVerdictError) as refused,
        ):
            check_merge_quality_verdict(ticket, _FORTY_HEX)

        assert "No critic was armed" in str(refused.value)
        assert "queue down" in str(refused.value)
        assert "has been armed" not in str(refused.value)

    def test_exhausted_critic_names_available_remedies(self) -> None:
        ticket = _ordinary_ticket()
        saturate_merge_claim(ticket, _FORTY_HEX, errors=(NON_HARNESS_ERROR,) * 3)
        with pytest.raises(MergeQualityVerdictError, match=r"t3 <overlay> ticket critic-record.*push a new commit"):
            check_merge_quality_verdict(ticket, _FORTY_HEX)

    def test_active_critic_is_a_wait_only_while_worker_can_run_it(self) -> None:
        ticket = _ordinary_ticket()
        with (
            patch("teatree.config.resolution.worker_is_quiescing", return_value=False),
            patch("teatree.core.gates.merge_quality_gate.flock_is_held", return_value=True),
        ):
            with pytest.raises(MergeAwaitingCriticError):
                check_merge_quality_verdict(ticket, _FORTY_HEX)
            claim = CriticDispatch.objects.get(ticket=ticket, transition="merge", head_sha=_FORTY_HEX)
            assert claim.task is not None
            claim.task.status = Task.Status.FAILED
            claim.task.save(update_fields=["status"])
            with pytest.raises(MergeQualityVerdictError):
                check_merge_quality_verdict(ticket, _FORTY_HEX)

    def test_expired_claim_refuses_even_while_critic_task_is_queued(self) -> None:
        ticket = _ordinary_ticket()
        with (
            patch("teatree.config.resolution.worker_is_quiescing", return_value=False),
            patch("teatree.core.gates.merge_quality_gate.flock_is_held", return_value=True),
        ):
            with pytest.raises(MergeAwaitingCriticError):
                check_merge_quality_verdict(ticket, _FORTY_HEX)
            claim = CriticDispatch.objects.get(ticket=ticket, transition="merge", head_sha=_FORTY_HEX)
            assert claim.task is not None
            assert claim.task.status in Task.Status.active()
            claim.deadline = timezone.now() - timedelta(seconds=1)
            claim.save(update_fields=["deadline"])
            with pytest.raises(MergeQualityVerdictError):
                check_merge_quality_verdict(ticket, _FORTY_HEX)

    def test_resolved_claim_refuses_even_while_critic_task_is_queued(self) -> None:
        ticket = _ordinary_ticket()
        with (
            patch("teatree.config.resolution.worker_is_quiescing", return_value=False),
            patch("teatree.core.gates.merge_quality_gate.flock_is_held", return_value=True),
        ):
            with pytest.raises(MergeAwaitingCriticError):
                check_merge_quality_verdict(ticket, _FORTY_HEX)
            claim = CriticDispatch.objects.get(ticket=ticket, transition="merge", head_sha=_FORTY_HEX)
            assert claim.task is not None
            assert claim.task.status in Task.Status.active()
            claim.state = CriticDispatch.State.RESOLVED
            claim.save(update_fields=["state"])
            with pytest.raises(MergeQualityVerdictError):
                check_merge_quality_verdict(ticket, _FORTY_HEX)

    def test_no_verdict_refuses_a_directive_keystone(self) -> None:
        ticket = _directive_ticket()
        with pytest.raises(MergeQualityVerdictError, match="no recorded merge-quality CriticVerdict"):
            check_merge_quality_verdict(ticket, _FORTY_HEX)

    def test_clean_verdict_passes(self) -> None:
        ticket = _directive_ticket()
        _record_merge_verdict(ticket, items=_clean_verdict_items())
        check_merge_quality_verdict(ticket, _FORTY_HEX)  # no raise

    def test_vacuous_test_value_fail_refuses_and_records_a_finding(self) -> None:
        # Anti-vacuity (a): a vacuous test → test_value FAIL → refuse + finding.
        ticket = _directive_ticket()
        _record_merge_verdict(
            ticket, items=[_fail("test_value", "test_x asserts True — vacuous"), _pass("cleanliness")]
        )
        with pytest.raises(MergeQualityVerdictError, match="test_value"):
            check_merge_quality_verdict(ticket, _FORTY_HEX)
        assert CriticFinding.objects.filter(ticket=ticket, transition="merge", rubric_item="test_value").exists()

    def test_test_value_both_directions(self) -> None:
        # Anti-vacuity (b): a bloated/redundant set FAILS, a genuine non-redundant test PASSES.
        bloated = _directive_ticket()
        _record_merge_verdict(
            bloated,
            items=[_fail("test_value", "3 tests assert the same branch — redundant bloat"), _pass("cleanliness")],
        )
        with pytest.raises(MergeQualityVerdictError, match="test_value"):
            check_merge_quality_verdict(bloated, _FORTY_HEX)

        genuine = _directive_ticket()
        _record_merge_verdict(genuine, items=_clean_verdict_items())
        check_merge_quality_verdict(genuine, _FORTY_HEX)  # no raise — the both-directions proof

    def test_non_clean_cleanliness_fail_refuses_and_records_a_finding(self) -> None:
        # Anti-vacuity (c): a non-clean change (unjustified suppression / poor typing) → cleanliness FAIL.
        ticket = _directive_ticket()
        _record_merge_verdict(
            ticket,
            items=[_pass("test_value"), _fail("cleanliness", "src/x.py:3 smuggles `Any`; a # noqa hides the cause")],
        )
        with pytest.raises(MergeQualityVerdictError, match="cleanliness"):
            check_merge_quality_verdict(ticket, _FORTY_HEX)
        assert CriticFinding.objects.filter(ticket=ticket, transition="merge", rubric_item="cleanliness").exists()

    def test_omitted_item_is_unmet_and_refuses(self) -> None:
        # The anti-vacuity floor: a verdict silent on cleanliness cannot wave the merge through.
        ticket = _directive_ticket()
        _record_merge_verdict(ticket, items=[_pass("test_value")])
        with pytest.raises(MergeQualityVerdictError, match="cleanliness"):
            check_merge_quality_verdict(ticket, _FORTY_HEX)

    def test_uncited_pass_is_unmet_and_refuses(self) -> None:
        # Anti-theater: an uncited pass is downgraded to instrumentation_gap → unmet → refuse.
        ticket = _directive_ticket()
        _record_merge_verdict(
            ticket, items=[{"slug": "test_value", "status": "pass", "citation": ""}, _pass("cleanliness")]
        )
        with pytest.raises(MergeQualityVerdictError, match="test_value"):
            check_merge_quality_verdict(ticket, _FORTY_HEX)

    def test_verdict_at_a_different_head_does_not_cover(self) -> None:
        # A push after judging moves the head → the old verdict no longer covers it → refuse.
        ticket = _directive_ticket()
        _record_merge_verdict(ticket, items=_clean_verdict_items(), head_sha=_OTHER_HEX)
        with pytest.raises(MergeQualityVerdictError, match="no recorded merge-quality CriticVerdict"):
            check_merge_quality_verdict(ticket, _FORTY_HEX)

    def test_ordinary_ticket_is_gated_unconditionally(self) -> None:
        ticket = _ordinary_ticket()
        with pytest.raises(MergeQualityVerdictError):
            check_merge_quality_verdict(ticket, _FORTY_HEX)


class TestFindingsFeedBack(TestCase):
    def test_a_now_clean_head_clears_the_stale_finding(self) -> None:
        ticket = _directive_ticket()
        _record_merge_verdict(ticket, items=[_fail("test_value", "vacuous"), _pass("cleanliness")])
        with pytest.raises(MergeQualityVerdictError):
            check_merge_quality_verdict(ticket, _FORTY_HEX)
        assert CriticFinding.objects.filter(ticket=ticket, transition="merge", rubric_item="test_value").exists()

        _record_merge_verdict(ticket, items=_clean_verdict_items())  # re-judged clean at the same head
        check_merge_quality_verdict(ticket, _FORTY_HEX)
        assert not CriticFinding.objects.filter(ticket=ticket, transition="merge").exists()


class TestRatifiedTestStrategyAnchor(TestCase):
    def test_later_head_contract_carries_prior_judgment_and_delta(self) -> None:
        ticket = _ordinary_ticket()
        _record_merge_verdict(
            ticket, items=[_fail("test_value", "tests/test_value.py:9 misses edge")], head_sha=_OTHER_HEX
        )
        with (
            patch("teatree.core.review.critic_continuity.dispatch_worktree_path", return_value="/tmp/review"),
            patch("teatree.core.review.critic_continuity.read_review_evidence", return_value=None),
            patch(
                "teatree.core.review.critic_continuity.git.run_strict",
                side_effect=["@@ -9 +9 @@\n-old\n+old-pr", "@@ -9 +9 @@\n-old\n+new"],
            ) as diff,
        ):
            contract = build_merge_quality_contract(ticket, _FORTY_HEX)
        assert _OTHER_HEX in contract
        assert "tests/test_value.py:9 misses edge" in contract
        assert "current PR diff" in contract
        assert "+new" in contract
        assert "fixed or not fixed" in contract
        diff.assert_any_call(repo="/tmp/review", args=["diff", "--unified=0", f"origin/main...{_OTHER_HEX}", "--"])
        diff.assert_any_call(repo="/tmp/review", args=["diff", "--unified=0", f"origin/main...{_FORTY_HEX}", "--"])

    def test_merge_critic_contract_names_the_shared_finding_standard(self) -> None:
        contract = build_merge_quality_contract(_ordinary_ticket(), _FORTY_HEX)
        assert "vacuous test" in contract
        assert "NIT" in contract
        assert '"kind": "blocking"|"nit"' in contract
        assert '"points": [' in contract
        assert '"summary": "<specific finding>"' in contract
        assert "redundant_with row" in contract
        assert "blocking test_value point" in contract
        assert "duplicate definition" in contract
        assert "blocking cleanliness point" in contract

    def test_directive_anchor_is_the_sketch_acceptance_tests(self) -> None:
        ticket = _directive_ticket(with_sketch=True)
        anchor = ratified_test_strategy(ticket)
        assert "test_pr_budget_gate.py::TestBudget::test_refused" in anchor
        assert anchor in build_merge_quality_contract(ticket, _FORTY_HEX)

    def test_ordinary_anchor_is_the_plan_test_strategy_section(self) -> None:
        ticket = _ordinary_ticket()
        PlanArtifact.objects.create(
            ticket=ticket,
            plan_text="plan body",
            recorded_by="planner",
            base_sha=_FORTY_HEX,
            adequacy=dict(all_negated_adequacy("cover the budget-count branch and the 0-neutral branch")),
        )
        anchor = ratified_test_strategy(ticket)
        assert "budget-count branch" in anchor


class TestTheContractIsExhaustiveAndRemembersEveryRound(TestCase):
    def test_supplied_changed_tests_are_named_as_current_head_context(self) -> None:
        changed = ["tests/alpha.py::test_edge", "tests/beta.py::TestFlow::test_retry"]

        contract = build_merge_quality_contract(_ordinary_ticket(), _FORTY_HEX, changed_tests=changed)

        assert "Tests changed since the last passing head" in contract
        assert "- tests/alpha.py::test_edge" in contract
        assert "- tests/beta.py::TestFlow::test_retry" in contract

    def test_it_requires_every_redundant_or_vacuous_test_in_one_citation(self) -> None:
        contract = build_merge_quality_contract(_ordinary_ticket(), _FORTY_HEX)

        assert "EVERY redundant or vacuous test in ONE `test_value` citation, one per line" in contract
        assert "`REDUNDANT <test node> — pinned by <test node>`" in contract
        assert "`VACUOUS <test node> — <why>`" in contract

    def test_it_lists_every_earlier_verdict_and_asks_for_consistency(self) -> None:
        ticket = _ordinary_ticket()
        oldest, newer = "c" * 40, _OTHER_HEX
        CriticVerdict.objects.create(
            ticket=ticket,
            transition="merge",
            head_sha=oldest,
            grader_identity="critic-agent-7",
            items=[_fail("test_value", "tests/old.py::t_first is vacuous")],
        )
        CriticVerdict.objects.create(
            ticket=ticket,
            transition="merge",
            head_sha=newer,
            grader_identity="critic-agent-7",
            items=[_pass("test_value"), _fail("cleanliness", "src/x.py:4 duplicate")],
        )

        contract = build_merge_quality_contract(ticket, _FORTY_HEX)

        assert f"{oldest} test_value: fail; tests/old.py::t_first is vacuous" in contract
        assert f"{newer} cleanliness: fail; src/x.py:4 duplicate" in contract
        assert f"{newer} test_value: pass;" in contract
        assert "stay consistent with these earlier verdicts" in contract
        assert "must say what changed" in contract

    def test_a_first_pass_contract_has_no_history(self) -> None:
        contract = build_merge_quality_contract(_ordinary_ticket(), _FORTY_HEX)

        assert "EARLIER MERGE VERDICTS" not in contract
        assert "stay consistent" not in contract


class TestArming(TestCase):
    def test_supplied_changed_tests_reach_the_armed_critic_task(self) -> None:
        ticket = _ordinary_ticket()

        with pytest.raises(MergeQualityVerdictError):
            check_merge_quality_verdict(ticket, _FORTY_HEX, changed_tests=["tests/alpha.py::test_edge"])

        dispatch = CriticDispatch.objects.get(ticket=ticket, transition="merge", head_sha=_FORTY_HEX)
        assert dispatch.task is not None
        assert "- tests/alpha.py::test_edge" in dispatch.task.execution_reason

    def test_no_verdict_arms_the_async_critic_at_the_head(self) -> None:
        ticket = _directive_ticket()
        with contextlib.suppress(MergeQualityVerdictError):
            check_merge_quality_verdict(ticket, _FORTY_HEX)
        dispatch = CriticDispatch.objects.filter(ticket=ticket, transition="merge", head_sha=_FORTY_HEX).first()
        assert dispatch is not None
        assert dispatch.task is not None
        assert dispatch.task.phase == "critic_reviewing"

    def test_a_clean_verdict_arms_nothing(self) -> None:
        ticket = _directive_ticket()
        _record_merge_verdict(ticket, items=_clean_verdict_items())
        check_merge_quality_verdict(ticket, _FORTY_HEX)
        assert not CriticDispatch.objects.filter(ticket=ticket, transition="merge").exists()


class TestTransitionScoping(TestCase):
    """The merge items are keyed to ``merge`` — a mark_delivered verdict never satisfies the merge gate."""

    def test_a_mark_delivered_verdict_does_not_cover_the_merge_gate(self) -> None:
        ticket = _directive_ticket()
        CriticVerdict.record_from_envelope(
            ticket=ticket,
            transition="mark_delivered",
            head_sha=_FORTY_HEX,
            envelope={"grader_identity": "critic-agent-7", "items": _clean_verdict_items()},
        )
        with pytest.raises(MergeQualityVerdictError, match="no recorded merge-quality CriticVerdict"):
            check_merge_quality_verdict(ticket, _FORTY_HEX)

    def test_a_merge_finding_is_recorded_under_the_merge_transition(self) -> None:
        ticket = _directive_ticket()
        _record_merge_verdict(ticket, items=[_fail("test_value", "vacuous"), _pass("cleanliness")])
        with pytest.raises(MergeQualityVerdictError):
            check_merge_quality_verdict(ticket, _FORTY_HEX)
        assert CriticFinding.objects.filter(ticket=ticket, transition="merge").exists()
        assert not CriticFinding.objects.filter(ticket=ticket, transition="mark_delivered").exists()


class TestNitReceiptGate(TestCase):
    def _retry_ticket(self, status: str) -> tuple[Ticket, str, NitPoint]:
        ticket = _ordinary_ticket()
        pr_id = 4040 + ticket.pk
        pr_url = f"https://gitlab.com/souliane/teatree/-/merge_requests/{pr_id}"
        PullRequest.objects.create(
            ticket=ticket, overlay="t3-teatree", url=pr_url, repo="souliane/teatree", iid=str(pr_id)
        )
        point = NitPoint("src/example.py", 8, "Rename helper")
        _record_merge_verdict(
            ticket,
            items=[
                _pass("test_value"),
                {
                    "slug": "cleanliness",
                    "status": "fail",
                    "citation": "src/example.py:8",
                    "points": [{"kind": "nit", "summary": point.summary, "file": point.file, "line": point.line}],
                },
            ],
        )
        ticket.merge_extra(merge_into_dicts={"nit_publication": {_FORTY_HEX: {"status": status}}})
        return ticket, pr_url, point

    def test_pending_and_failed_nit_markers_retry_publication(self) -> None:
        for status in ("pending", "failed"):
            ticket, pr_url, point = self._retry_ticket(status)

            def publish(_ticket: Ticket, _pr_url: str, _head: str, _points: tuple[NitPoint, ...]) -> None:
                _ticket.merge_extra(
                    merge_into_dicts={
                        "nit_lane_receipts": {
                            nit_point_marker(_pr_url, _head, _points[0]): {
                                "head_sha": _head,
                                "issue_url": "https://gitlab.com/souliane/teatree/-/issues/10",
                                "thread_id": "thread-1",
                            }
                        }
                    }
                )

            with patch("teatree.core.review.nit_publish.publish_nits", side_effect=publish) as publish_call:
                check_merge_quality_verdict(ticket, _FORTY_HEX)
            publish_call.assert_called_once_with(ticket, pr_url, _FORTY_HEX, (point,))
            ticket.refresh_from_db()
            assert ticket.extra["nit_publication"][_FORTY_HEX]["status"] == "published"

    def test_on_behalf_block_in_nit_retry_is_a_merge_verdict_refusal(self) -> None:
        ticket, _, _ = self._retry_ticket("failed")
        with (
            patch(
                "teatree.core.review.nit_publish.publish_nits",
                side_effect=OnBehalfPostBlockedError("issue", "post_review_nit"),
            ),
            pytest.raises(MergeQualityVerdictError, match="NIT publication retry refused"),
        ):
            check_merge_quality_verdict(ticket, _FORTY_HEX)

    def test_graphql_runtime_error_in_nit_retry_is_a_merge_verdict_refusal(self) -> None:
        ticket, _, _ = self._retry_ticket("pending")
        with (
            patch("teatree.core.review.nit_publish.publish_nits", side_effect=RuntimeError("GraphQL failed")),
            pytest.raises(MergeQualityVerdictError, match="NIT publication retry refused: GraphQL failed"),
        ):
            check_merge_quality_verdict(ticket, _FORTY_HEX)

    def test_advisory_point_needs_a_receipt_at_the_same_head(self) -> None:
        ticket = _ordinary_ticket()
        pr_url = "https://gitlab.com/souliane/teatree/-/merge_requests/4040"
        PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=pr_url, repo="souliane/teatree", iid="4040")
        point = NitPoint("src/example.py", 8, "Rename helper")
        _record_merge_verdict(
            ticket,
            items=[
                _pass("test_value"),
                {
                    "slug": "cleanliness",
                    "status": "fail",
                    "citation": "src/example.py:8",
                    "points": [{"kind": "nit", "summary": point.summary, "file": point.file, "line": point.line}],
                },
            ],
        )

        with pytest.raises(MergeQualityVerdictError, match=r"NIT.*receipt"):
            check_merge_quality_verdict(ticket, _FORTY_HEX)

        ticket.merge_extra(
            merge_into_dicts={
                "nit_lane_receipts": {
                    nit_point_marker(pr_url, _FORTY_HEX, point): {
                        "head_sha": _FORTY_HEX,
                        "issue_url": "https://gitlab.com/souliane/teatree/-/issues/10",
                        "thread_id": "thread-1",
                    }
                }
            }
        )
        check_merge_quality_verdict(ticket, _FORTY_HEX)


# --------------------------------------------------------------------------- #
# End-to-end: the gate fires at the REAL execute_bound_merge chokepoint.
# --------------------------------------------------------------------------- #
_SLUG = "souliane/teatree"
_PR = 4040


def _keystone_fixtures(ticket: Ticket) -> MergeClear:
    """A cold-review verdict + PR row + green CLEAR bound to ``_FORTY_HEX`` for *ticket*.

    The audited bypass is recorded too, so the merge-quality gate is the one that fires
    here — the sibling rubric gate at the same chokepoint would otherwise refuse first.
    """
    waive_rubric(ticket)
    ticket.record_anti_vacuity_attestation(_FORTY_HEX, "ACs checked against diff", [], no_new_tests=True)
    ReviewVerdict.record(
        pr_id=_PR, slug=_SLUG, reviewed_sha=_FORTY_HEX, verdict="merge_safe", reviewer_identity="cold-reviewer"
    )
    PullRequest.objects.create(
        ticket=ticket,
        overlay="t3-teatree",
        repo=_SLUG,
        iid=str(_PR),
        url=f"https://gitlab.com/{_SLUG}/-/merge_requests/{_PR}",
    )
    return MergeClear.objects.create(
        ticket=ticket,
        pr_id=_PR,
        slug=_SLUG,
        reviewed_sha=_FORTY_HEX,
        reviewer_identity="cold-reviewer",
        gh_verify_result=MergeClear.VerifyResult.GREEN,
        blast_class=MergeClear.BlastClass.DOCS,
        host_kind="gitlab",
    )


class TestKeystoneWiring(TestCase):
    """The keystone requires a clean verdict for directive and ordinary tickets."""

    @pytest.fixture(autouse=True)
    def _skip_author_gate(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.core.merge.execution.assert_merge_provenance_trusted", lambda **_: None)

    def _merge(self, clear: MergeClear) -> object:
        with patch_gitlab(GitLabApiStub(sha=_FORTY_HEX)):
            return merge_ticket_pr(clear=clear, executing_loop_identity="merge-loop")

    def test_directive_keystone_refused_without_a_clean_verdict(self) -> None:
        ticket = _directive_ticket()
        clear = _keystone_fixtures(ticket)
        with pytest.raises(MergePreconditionError, match="no recorded merge-quality CriticVerdict"):
            self._merge(clear)
        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert clear.consumed_at is None
        assert not MergeAudit.objects.filter(clear=clear).exists()
        # satisfiable, not suppression: the async merge critic was armed at the head.
        assert CriticDispatch.objects.filter(ticket=ticket, transition="merge", head_sha=_FORTY_HEX).exists()

    def test_directive_keystone_merges_with_a_clean_verdict(self) -> None:
        ticket = _directive_ticket()
        clear = _keystone_fixtures(ticket)
        _record_merge_verdict(ticket, items=_clean_verdict_items())
        outcome = self._merge(clear)
        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert outcome.merged_sha
        assert ticket.state == Ticket.State.MERGED
        assert clear.consumed_at is not None

    def test_ordinary_keystone_refuses_without_a_merge_verdict(self) -> None:
        ticket = _ordinary_ticket()
        clear = _keystone_fixtures(ticket)
        with pytest.raises(MergePreconditionError, match="no recorded merge-quality CriticVerdict"):
            self._merge(clear)
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_ordinary_keystone_merges_with_a_clean_verdict(self) -> None:
        ticket = _ordinary_ticket()
        clear = _keystone_fixtures(ticket)
        review = ReviewVerdict.objects.get(slug=_SLUG, pr_id=_PR, reviewed_sha=_FORTY_HEX)
        with (
            patch("teatree.core.gates.merge_critic_arm._reviewed_pr_is_current", return_value=True),
            self.captureOnCommitCallbacks(execute=True),
        ):
            arm_for_recorded_review(review)
        assert CriticDispatch.objects.filter(ticket=ticket, transition="merge", head_sha=_FORTY_HEX).exists()
        _record_merge_verdict(ticket, items=_clean_verdict_items())
        outcome = self._merge(clear)
        ticket.refresh_from_db()
        assert outcome.merged_sha
        assert ticket.state == Ticket.State.MERGED


class TestRecordedPassChainsToASweepMerge(TestCase):
    """A recorded pass arms the critic; the armed task's own verdict lets the first sweep tick merge."""

    @pytest.fixture(autouse=True)
    def _sweep_preconditions(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.core.merge.execution.assert_merge_provenance_trusted", lambda **_: None)
        monkeypatch.setattr("teatree.core.review.head_provenance.repo_is_internal", lambda *a, **k: True)
        monkeypatch.setattr(
            "teatree.core.merge.ci_rollup.CodeHostQuery.pr_changed_paths", lambda *a, **k: ["README.md"]
        )

    def test_the_armed_critics_own_verdict_lets_the_first_sweep_tick_merge(self) -> None:
        ticket = _ordinary_ticket()
        clear = _keystone_fixtures(ticket)
        review = ReviewVerdict.objects.get(slug=_SLUG, pr_id=_PR, reviewed_sha=_FORTY_HEX)
        assert not CriticDispatch.objects.filter(ticket=ticket).exists()

        with (
            patch("teatree.core.gates.merge_critic_arm._reviewed_pr_is_current", return_value=True),
            self.captureOnCommitCallbacks(execute=True),
        ):
            arm_for_recorded_review(review)

        armed = CriticDispatch.objects.get(ticket=ticket, transition="merge", head_sha=_FORTY_HEX)
        assert armed.task is not None
        envelope = {
            "summary": "merge critic done",
            "critic_verdict": {"grader_identity": "critic-agent-7", "items": _clean_verdict_items()},
        }
        assert record_returned_critic_verdict(armed.task, envelope) == ""

        scanner = PrSweepScanner(
            repos=(_SLUG,),
            api=FakePrApiClient(prs_by_slug={_SLUG: [_open_pr(pr_id=_PR, head=_FORTY_HEX)]}),
            keystone=CallCommandMergeKeystone(),
            notifier=NullMergeNotifier(),
            overlay="teatree",
            self_identities=("souliane",),
        )
        with declaring([entry("teatree", _SLUG)]), patch_gitlab(GitLabApiStub(sha=_FORTY_HEX)):
            signals = scanner.scan()

        assert [signal.kind for signal in signals] == ["pr_sweep.merged"], [(s.summary, s.payload) for s in signals]
        ticket.refresh_from_db()
        clear.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert clear.consumed_at is not None
        assert CriticDispatch.objects.filter(ticket=ticket, transition="merge").count() == 1


class TestResolveGatedTicketFailsClosed(TestCase):
    """A directive PR with a missing/mis-cased PR-ledger row must NOT skip the gate.

    A directive PR's ledger row can be missing (or mis-cased vs a case-insensitive
    slug). The CLEAR's ticket FK is the fallback handle, so the fail-closed gate runs.
    """

    def _clear_only(self, ticket: Ticket, *, slug: str = _SLUG) -> MergeClear:
        return MergeClear.objects.create(
            ticket=ticket,
            pr_id=_PR,
            slug=slug,
            reviewed_sha=_FORTY_HEX,
            reviewer_identity="cold-reviewer",
            gh_verify_result=MergeClear.VerifyResult.GREEN,
            blast_class=MergeClear.BlastClass.DOCS,
        )

    def test_directive_with_no_pr_row_is_gated_via_clear(self) -> None:
        ticket = _directive_ticket()
        self._clear_only(ticket)  # NO PullRequest ledger row
        with pytest.raises(MergeQualityVerdictError, match="no recorded merge-quality CriticVerdict"):
            assert_merge_quality_verdict(slug=_SLUG, pr_id=_PR, head_sha=_FORTY_HEX)

    def test_directive_with_miscased_pr_slug_still_resolves(self) -> None:
        ticket = _directive_ticket()
        # PR ledger row recorded with a different slug CASE than the merge slug.
        PullRequest.objects.create(
            ticket=ticket, overlay="t3-teatree", repo="Souliane/Teatree", iid=str(_PR), url="https://x/y"
        )
        with pytest.raises(MergeQualityVerdictError, match="no recorded merge-quality CriticVerdict"):
            assert_merge_quality_verdict(slug=_SLUG, pr_id=_PR, head_sha=_FORTY_HEX)

    def test_directive_with_clean_verdict_passes(self) -> None:
        ticket = _directive_ticket()
        self._clear_only(ticket)
        _record_merge_verdict(ticket, items=_clean_verdict_items())
        assert_merge_quality_verdict(slug=_SLUG, pr_id=_PR, head_sha=_FORTY_HEX)  # no raise

    def test_critic_verdict_on_clear_ticket_covers_the_pr_ledger_ticket(self) -> None:
        ledger_ticket = _ordinary_ticket()
        clear_ticket = _ordinary_ticket()
        PullRequest.objects.create(
            ticket=ledger_ticket,
            overlay="t3-teatree",
            repo=_SLUG,
            iid=str(_PR),
            url=f"https://gitlab.com/{_SLUG}/-/merge_requests/{_PR}",
        )
        self._clear_only(clear_ticket)
        _record_merge_verdict(clear_ticket, items=_clean_verdict_items())

        assert_merge_quality_verdict(slug=_SLUG, pr_id=_PR, head_sha=_FORTY_HEX)

    def test_changed_tests_reach_critic_when_related_ticket_has_no_verdict(self) -> None:
        ledger_ticket = _ordinary_ticket()
        clear_ticket = _ordinary_ticket()
        PullRequest.objects.create(
            ticket=ledger_ticket,
            overlay="t3-teatree",
            repo=_SLUG,
            iid=str(_PR),
            url=f"https://gitlab.com/{_SLUG}/-/merge_requests/{_PR}",
        )
        self._clear_only(clear_ticket)

        with pytest.raises(MergeQualityVerdictError):
            assert_merge_quality_verdict(
                slug=_SLUG, pr_id=_PR, head_sha=_FORTY_HEX, changed_tests=["tests/alpha.py::test_edge"]
            )

        dispatch = CriticDispatch.objects.get(ticket=ledger_ticket, transition="merge", head_sha=_FORTY_HEX)
        assert dispatch.task is not None
        assert "- tests/alpha.py::test_edge" in dispatch.task.execution_reason

    def test_no_pr_and_no_clear_is_a_noop(self) -> None:
        assert_merge_quality_verdict(slug=_SLUG, pr_id=_PR, head_sha=_FORTY_HEX)  # nothing to gate


class TestHarnessOutageRearmAtTheGate(TestCase):
    """The sweep's merge attempt re-arms a critic that never got to run; it never re-arms one that judged."""

    def _check(self, ticket: Ticket) -> None:
        with (
            patch("teatree.config.resolution.worker_is_quiescing", return_value=False),
            patch("teatree.core.gates.merge_quality_gate.flock_is_held", return_value=True),
        ):
            check_merge_quality_verdict(ticket, _FORTY_HEX)

    def test_a_claim_spent_on_harness_crashes_is_re_armed_and_awaited(self) -> None:
        ticket = _ordinary_ticket()
        stale = saturate_merge_claim(ticket, _FORTY_HEX)

        with pytest.raises(MergeAwaitingCriticError):
            self._check(ticket)

        claim = CriticDispatch.objects.get(pk=stale.pk)
        assert claim.attempts == 1
        assert claim.task_id != stale.task_id
        assert Task.objects.filter(ticket=ticket, phase="critic_reviewing", status=Task.Status.PENDING).count() == 1

    def test_a_claim_spent_on_harness_crashes_inside_its_pause_refuses_as_exhausted_and_arms_nothing(self) -> None:
        ticket = _ordinary_ticket()
        saturate_merge_claim(ticket, _FORTY_HEX, deadline_in=timedelta(minutes=30))

        with pytest.raises(MergeQualityVerdictError, match="retry budget is exhausted"):
            self._check(ticket)

        assert Task.objects.filter(ticket=ticket, phase="critic_reviewing").count() == 1

    def test_a_spent_claim_whose_last_critic_is_still_running_is_awaited_not_refused(self) -> None:
        ticket = _ordinary_ticket()
        claim = saturate_merge_claim(ticket, _FORTY_HEX, deadline_in=timedelta(minutes=30))
        Task.objects.filter(pk=claim.task_id).update(status=Task.Status.CLAIMED)

        with pytest.raises(MergeAwaitingCriticError):
            self._check(ticket)
