import json
import tempfile
from io import StringIO
from pathlib import Path
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import pytest
import yaml
from django.core.management import call_command
from django.test import TestCase
from typer.testing import CliRunner

from teatree.agents.model_tiering import phase_models, resolve_spawn_model, tier_models
from teatree.cli import app
from teatree.config.registries import COLD_SETTINGS
from teatree.core.models import PullRequest, ReviewVerdict, Rubric, Task, Ticket
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.types import RubricGrade
from teatree.deploy_layout import HEADLESS_SETTINGS_TEMPLATE
from teatree.eval.model_resolution import resolve_pydantic_ai_spec_model, resolve_spec_model
from teatree.eval.models import EvalSpec
from teatree.loop.scanners.pr_sweep import PrSummary, PrSweepScanner
from teatree.loop.scanners.pr_sweep_adapters import AutoReviewTaskDispatcher, NullMergeNotifier
from teatree.loop.scanners.pr_sweep_review_gate import ReviewArmContext, rubric_hold
from tests._control_store import bound_control_store
from tests._declared_repos import declaring, entry
from tests._dispatched_verdicts import dispatched_review_task
from tests._gitlab_merge_stub import GitLabApiStub, patch_gitlab
from tests.factories import TEST_ADEQUACY, planned_ticket
from tests.teatree_loop.test_pr_sweep_scanner import FakeKeystone, FakePrApiClient

if TYPE_CHECKING:
    from teatree.core.management.commands._rubric_commands import RubricShowResult

_ROOT = Path(__file__).resolve().parents[2]
_SLUG = "example-org/example-repo"
_HEAD = "a" * 40
_PR = 37
_URL = f"https://gitlab.com/{_SLUG}/-/merge_requests/{_PR}"
_SONNET = "claude-sonnet-5-5"
_CITATION = "pytest tests/teatree_core/test_defaults_and_rubric_completion.py"


class TestShippedModels(TestCase):
    def test_the_architectural_review_resolves_to_the_frontier_model_opus(self) -> None:
        assert tier_models()["frontier"] == "claude-opus-5-5"
        assert phase_models()["architectural_review"] == "frontier"
        assert resolve_spawn_model("architectural_review", skills=[]) == "claude-opus-5-5"

    def test_direct_session_template_keeps_opus_only_as_advisor(self) -> None:
        settings = json.loads((_ROOT / HEADLESS_SETTINGS_TEMPLATE).read_text())
        assert settings["model"] == _SONNET
        assert settings["advisorModel"] == "claude-opus-5-5"

    def test_resolving_a_shared_model_preserves_its_phase_tier_for_the_backend(self) -> None:
        bound_control_store(self).set_settings(
            {
                "agent_tier_models": {"frontier": _SONNET, "balanced": _SONNET},
                "agent_pydantic_ai_tier_models": {"frontier": "provider/reasoner", "balanced": "provider/general"},
            }
        )
        spec = EvalSpec(
            name="example",
            scenario="sc",
            agent_path="skills/code/SKILL.md",
            prompt="p",
            matchers=(),
            source_path=Path("scenario.yaml"),
            phase="planning",
        )

        resolved = resolve_spec_model(spec)

        assert resolve_pydantic_ai_spec_model(resolved, configured_model=None) == "provider/reasoner"

    def test_a_shared_model_matrix_records_the_balanced_tier_without_frontier_permission(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        matrix, target = root / "matrix.json", root / "baseline.yaml"
        matrix.write_text(
            json.dumps(
                {
                    "models": [_SONNET],
                    "scenarios": [
                        {
                            "name": "example",
                            "results": {
                                _SONNET: {
                                    "passed": True,
                                    "skipped": False,
                                    "errored": False,
                                    "score": 1.0,
                                    "trials": 1,
                                }
                            },
                        }
                    ],
                }
            )
        )
        spec = EvalSpec(
            name="example",
            scenario="sc",
            agent_path="skills/code/SKILL.md",
            prompt="p",
            matchers=(),
            source_path=root / "scenario.yaml",
        )
        defaults = cast("dict[str, str]", COLD_SETTINGS["agent_tier_models"].default)
        with (
            patch.dict(defaults, {"frontier": _SONNET, "balanced": _SONNET}),
            patch("teatree.cli.eval.set_baseline.discover_specs", return_value=[spec]),
        ):
            result = CliRunner().invoke(app, ["eval", "set-baseline", "--from", str(matrix), "--out", str(target)])

        assert result.exit_code == 0, result.output
        assert yaml.safe_load(target.read_text())["scenarios"] == {"example": "balanced"}


class TestRubricCompletion(TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("teatree.core.backend_factory.messaging_from_overlay", return_value=None))
        self.enterContext(declaring([entry("example-repo", _SLUG)]))
        self.ticket = planned_ticket(
            overlay="t3-teatree",
            issue_url=f"https://github.com/{_SLUG}/issues/19",
            state=Ticket.State.PR_OPENED,
        )
        PullRequest.objects.create(
            ticket=self.ticket,
            overlay=self.ticket.overlay,
            repo=_SLUG,
            iid=str(_PR),
            url=_URL,
        )

    def _rubric(self) -> Rubric:
        rubric = Rubric.add_criteria(self.ticket, ["[behaviour] The expected result is recorded at the reviewed head."])
        assert rubric is not None
        return rubric

    def _grades(self, rubric: Rubric) -> list[RubricGrade]:
        return [
            {
                "ordinal": row.ordinal,
                "text_hash": row.text_hash,
                "status": "pass",
                "rationale": _CITATION,
            }
            for row in rubric.criteria.all()
        ]

    def _review(self) -> None:
        ReviewVerdict.record(
            ticket=self.ticket,
            slug=_SLUG,
            pr_id=_PR,
            reviewed_sha=_HEAD,
            reviewer_identity="cold-reviewer",
            verdict="merge_safe",
            task=dispatched_review_task(slug=_SLUG, pr_id=_PR, sha=_HEAD),
        )

    def _scan(self) -> None:
        pr = PrSummary(
            slug=_SLUG,
            number=_PR,
            head_sha=_HEAD,
            is_draft=False,
            has_changes_requested=False,
            url=_URL,
            author="owner",
            same_repo=True,
        )
        scanner = PrSweepScanner(
            repos=(_SLUG,),
            api=FakePrApiClient(prs_by_slug={_SLUG: [pr]}, bound_merge_succeeds=False),
            keystone=FakeKeystone(),
            notifier=NullMergeNotifier(),
            overlay=self.ticket.overlay,
            solo_overlay=True,
            auto_review_dispatch=True,
            review_dispatcher=AutoReviewTaskDispatcher(),
            self_identities=("owner",),
        )
        with (
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.pr_changed_paths", return_value=["src/example.py"]),
            patch("teatree.core.merge.ci_rollup.CodeHostQuery.required_checks_status", return_value="green"),
            patch("teatree.core.review.head_provenance.repo_is_internal", return_value=True),
        ):
            scanner.scan()

    def _hold(self) -> str | None:
        pr = PrSummary(
            slug=_SLUG,
            number=_PR,
            head_sha=_HEAD,
            is_draft=False,
            has_changes_requested=False,
            url=_URL,
            author="owner",
            same_repo=True,
        )
        ctx = ReviewArmContext(
            dispatcher=AutoReviewTaskDispatcher(),
            enabled=True,
            self_identities=("owner",),
            overlay=self.ticket.overlay,
        )
        attempt = rubric_hold(pr, ctx=ctx)
        if attempt is None:
            return None
        assert attempt.decision == "skip"
        return attempt.reason

    def test_a_merge_safe_pull_request_without_a_rubric_is_held_for_a_planning_amendment(self) -> None:
        self._review()

        assert self._hold() == "rubric_planning_required"
        assert Task.objects.filter(ticket=self.ticket, phase="planning").count() == 1

    def test_a_merge_safe_pull_request_with_ungraded_criteria_is_held_for_a_grading_pass(self) -> None:
        self._rubric()
        self._review()

        assert self._hold() == "rubric_reviewing_required"
        assert Task.objects.filter(ticket=self.ticket, phase="reviewing").count() == 1

    def test_a_fully_graded_rubric_does_not_hold_the_merge(self) -> None:
        rubric = self._rubric()
        rubric.apply_grades(self._grades(rubric), grader_identity="cold-reviewer", reviewed_sha=_HEAD)
        self._review()

        assert self._hold() is None
        assert not Task.objects.filter(ticket=self.ticket, phase__in=("planning", "reviewing")).exists()

    def test_the_audited_plan_bypass_is_never_held_for_a_rubric(self) -> None:
        PlanArtifact.record_bypass(
            ticket=self.ticket, plan_text="[audited bypass by alice] hotfix", recorded_by="alice"
        )
        self._review()

        assert self._hold() is None
        assert not Task.objects.filter(ticket=self.ticket, phase__in=("planning", "reviewing")).exists()

    def test_a_pull_request_with_no_merge_safe_verdict_is_not_held_for_a_rubric(self) -> None:
        assert self._hold() is None
        assert not Task.objects.filter(ticket=self.ticket, phase__in=("planning", "reviewing")).exists()

    def test_a_reviewer_plan_targets_the_ticket_the_pull_request_delivers(self) -> None:
        reviewer = Ticket.objects.create(overlay=self.ticket.overlay, role=Ticket.Role.REVIEWER, issue_url=_URL)
        manifest = {
            **TEST_ADEQUACY,
            "acceptance_criteria": {"content": ["[behaviour] The expected result is recorded."]},
        }

        PlanArtifact.record(
            ticket=reviewer,
            plan_text="Recover the acceptance criteria",
            recorded_by="planner",
            base_sha=_HEAD,
            adequacy=manifest,
        )

        assert Rubric.objects.active_for_ticket(self.ticket) is not None
        assert Rubric.objects.active_for_ticket(reviewer) is None

    def test_rubric_show_reports_the_criteria_and_the_head_their_grades_cover(self) -> None:
        rubric = self._rubric()
        rubric.apply_grades(self._grades(rubric), grader_identity="cold-reviewer", reviewed_sha=_HEAD)

        result = cast("RubricShowResult", call_command("ticket", "rubric-show", str(self.ticket.pk), stdout=StringIO()))

        assert result["ticket_id"] == self.ticket.pk
        assert result["criteria"][0]["ordinal"] == 0
        assert result["criteria"][0]["status"] == "pass"
        assert result["criteria"][0]["graded_sha"] == _HEAD

    def test_review_record_applies_returned_grades_at_its_recorded_head(self) -> None:
        rubric = self._rubric()
        with patch("teatree.core.management.commands._review_impl.trigger_sweep", return_value=[]):
            call_command(
                "review",
                "record",
                str(_PR),
                _SLUG,
                "--reviewed-sha",
                _HEAD,
                "--reviewer-identity",
                "cold-reviewer",
                "--rubric-grades-json",
                json.dumps(self._grades(rubric)),
                stdout=StringIO(),
            )

        assert rubric.is_fully_passed_at(_HEAD)
        assert not rubric.is_fully_passed_at("b" * 40)

    def test_missing_rubric_arms_one_planning_amendment_until_a_rubric_exists(self) -> None:
        self._review()
        self._scan()
        self._scan()

        assert Task.objects.filter(ticket=self.ticket, phase="planning").count() == 1
        self._rubric()
        self._scan()
        assert Task.objects.filter(ticket=self.ticket, phase="planning").count() == 1

    def test_pending_grades_at_an_unchanged_reviewed_head_arm_one_grading_task(self) -> None:
        rubric = self._rubric()
        self._review()
        self._scan()
        self._scan()

        assert Task.objects.filter(ticket=self.ticket, phase="reviewing").count() == 1
        rubric.apply_grades(self._grades(rubric), grader_identity="cold-reviewer", reviewed_sha=_HEAD)
        self._scan()
        assert Task.objects.filter(ticket=self.ticket, phase="reviewing").count() == 1

    def test_rubric_show_json_is_one_parseable_document(self) -> None:
        rubric = self._rubric()
        output = StringIO()
        result = cast(
            "RubricShowResult",
            call_command("ticket", "rubric-show", str(self.ticket.pk), "--json", stdout=output, stderr=StringIO()),
        )
        assert json.loads(output.getvalue()) == result
        assert result["rubric_id"] == rubric.pk

    def _refused_record(
        self, payload: object, *, because: str, identity: str = "cold-reviewer", extra: tuple[str, ...] = ()
    ) -> None:
        stderr = StringIO()
        with pytest.raises(SystemExit) as raised:
            call_command(
                "review",
                "record",
                str(_PR),
                _SLUG,
                "--reviewed-sha",
                _HEAD,
                "--reviewer-identity",
                identity,
                "--rubric-grades-json",
                json.dumps(payload),
                *extra,
                stdout=StringIO(),
                stderr=stderr,
            )
        assert raised.value.code == 1
        assert "record refused:" in stderr.getvalue()
        assert because in stderr.getvalue()

    def _assert_nothing_recorded(self, rubric: Rubric) -> None:
        assert not ReviewVerdict.objects.for_pr(_SLUG, _PR).exists()
        assert set(rubric.criteria.values_list("status", flat=True)) == {"pending"}

    def test_review_record_rejects_incomplete_grades_atomically(self) -> None:
        rubric = self._rubric()
        Rubric.add_criteria(self.ticket, ["[behaviour] The second result is verified at the reviewed head."])

        self._refused_record(self._grades(rubric)[:1], because="ungraded")

        self._assert_nothing_recorded(rubric)

    def test_review_record_of_merge_safe_over_a_fail_grade_records_a_hold_with_the_grade(self) -> None:
        rubric = self._rubric()
        failed = [{**row, "status": "fail"} for row in self._grades(rubric)]

        with (
            patch("teatree.core.management.commands._review_impl.trigger_sweep", return_value=[]),
            patch("teatree.core.management.commands._review_impl.publish_on_record", return_value=(False, "")),
        ):
            call_command(
                "review",
                "record",
                str(_PR),
                _SLUG,
                "--reviewed-sha",
                _HEAD,
                "--reviewer-identity",
                "cold-reviewer",
                "--verdict",
                "merge_safe",
                "--rubric-grades-json",
                json.dumps(failed),
                stdout=StringIO(),
                stderr=StringIO(),
            )

        [recorded] = ReviewVerdict.objects.for_pr(_SLUG, _PR)
        assert recorded.verdict == ReviewVerdict.Verdict.HOLD
        assert [finding.kind for finding in recorded.structured_findings] == ["blocking"]
        assert set(rubric.criteria.values_list("status", flat=True)) == {"fail"}

    def test_review_record_rejects_wrong_ticket_hash_and_maker_without_partial_grades(self) -> None:
        rubric = self._rubric()
        unrelated = planned_ticket(overlay="t3-teatree")
        grades = self._grades(rubric)
        requests = [
            ("cold-reviewer", grades, ("--ticket-id", str(unrelated.pk)), "does not belong to this pull request"),
            ("cold-reviewer", [{**grades[0], "text_hash": "stale-criterion"}], (), "stale-criterion"),
            ("maker", grades, (), "non-reviewer role"),
        ]
        for identity, payload, extra, because in requests:
            self._refused_record(payload, because=because, identity=identity, extra=extra)
            self._assert_nothing_recorded(rubric)

    def test_review_record_requires_a_current_text_hash_for_every_grade(self) -> None:
        rubric = self._rubric()
        Rubric.add_criteria(self.ticket, ["[behaviour] The second result is verified at the reviewed head."])
        first, second = self._grades(rubric)
        second["text_hash"] = " "

        with (
            patch("teatree.core.management.commands._review_impl.trigger_sweep", return_value=[]),
            patch("teatree.core.management.commands._review_impl.publish_on_record", return_value=(False, "")),
        ):
            self._refused_record([first, second], because="criterion #1 requires its current text_hash")

        self._assert_nothing_recorded(rubric)

    def test_a_verdict_refused_after_valid_grades_leaves_no_grade_behind(self) -> None:
        # The grades apply first; the merge-safe verdict with failed checks is refused after them. Only the
        # outer transaction in ``record_result`` takes the already-written grades back.
        rubric = self._rubric()

        with patch_gitlab(GitLabApiStub(sha=_HEAD, pipeline_status="failed")):
            self._refused_record(
                self._grades(rubric),
                because="can never carry gh_verify_result=failed",
                extra=("--gh-verify-result", "failed"),
            )

        self._assert_nothing_recorded(rubric)

    def test_a_known_failure_does_not_arm_another_grading_pass(self) -> None:
        rubric = self._rubric()
        rubric.apply_grades(
            [{**row, "status": "fail", "rationale": "Observed an incorrect result"} for row in self._grades(rubric)],
            grader_identity="cold-reviewer",
            reviewed_sha=_HEAD,
        )
        self._review()
        self._scan()
        assert not Task.objects.filter(ticket=self.ticket, phase="reviewing").exists()

    def test_a_reviewer_plan_without_an_owner_refuses_without_creating_rows(self) -> None:
        reviewer = Ticket.objects.create(overlay=self.ticket.overlay, role=Ticket.Role.REVIEWER, issue_url=_URL + "0")
        with pytest.raises(ValueError, match="owning ticket"):
            PlanArtifact.record(
                ticket=reviewer,
                plan_text="Recover acceptance criteria",
                recorded_by="planner",
                base_sha=_HEAD,
                adequacy={**TEST_ADEQUACY, "acceptance_criteria": {"content": ["[behaviour] The result is recorded."]}},
            )
        assert not PlanArtifact.objects.filter(ticket=reviewer).exists()
        assert Rubric.objects.active_for_ticket(reviewer) is None

    def test_stale_grades_at_the_old_head_get_a_current_head_grading_task(self) -> None:
        rubric = self._rubric()
        rubric.apply_grades(self._grades(rubric), grader_identity="cold-reviewer", reviewed_sha="b" * 40)
        self._review()
        self._scan()
        self._scan()
        task = Task.objects.get(ticket=self.ticket, phase="reviewing")
        assert _HEAD in task.execution_reason
        assert "rubric_grades" in task.execution_reason

    def test_a_completed_grading_task_does_not_repeat_and_replaced_criteria_can_be_graded(self) -> None:
        self._rubric()
        self._review()
        self._scan()
        task = Task.objects.get(ticket=self.ticket, phase="reviewing")
        Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)
        self._scan()
        assert Task.objects.filter(ticket=self.ticket, phase="reviewing").count() == 1
        Rubric.populate(self.ticket, ["[behaviour] The replacement result is verified."])
        self._scan()
        assert Task.objects.filter(ticket=self.ticket, phase="reviewing").count() == 2
