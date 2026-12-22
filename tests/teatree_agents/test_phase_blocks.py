"""Tests for teatree.agents.phase_blocks — the per-phase trailing context blocks."""

import ast
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

from django.test import TestCase

from teatree.agents.phase_blocks import (
    _reviewing_phase_lines,
    embedded_intake_survey_json,
    intake_survey_json,
    phase_specific_lines,
)
from teatree.agents.result_schema import RESULT_JSON_SCHEMA, JSONSchema
from teatree.agents.review_context_recorder import anti_vacuity_gap
from teatree.config.checkout_roots import checkout_roots
from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.modelkit.phase_tools import ENVELOPE_VERDICT_PHASES
from teatree.core.modelkit.phases import CANONICAL_PHASES
from teatree.core.modelkit.review_contract import ENVELOPE_FINDINGS_RULE
from teatree.core.models import AutoReviewDispatch, LandscapeArtifact, PullRequest, RoundMetric, Session, Task, Ticket
from teatree.core.models.fix_record_types import FIX_RECORD_FIELDS
from teatree.core.models.reviewer_identity import REVIEWER_IDENTITY_INSTRUCTION
from teatree.core.models.reviewer_lanes import assigned_reviewer_identity
from teatree.core.overlays.metadata import MetadataHooks
from teatree.utils.disposable_checkout import DISPOSABLE_ROOTS_ENV
from tests._overlay_hooks import hooked
from tests.conformance._src_tree import every_src_module


def _names_again(node: ast.AST, name: str) -> bool:
    if isinstance(node, ast.ImportFrom):
        return any(alias.name == name and alias.asname not in {None, name} for alias in node.names)
    if isinstance(node, ast.Assign | ast.AnnAssign):
        value = node.value
        return (isinstance(value, ast.Name) and value.id == name) or (
            isinstance(value, ast.Attribute) and value.attr == name
        )
    return False


def _task(phase: str, *, kind: Ticket.Kind = Ticket.Kind.FEATURE) -> Task:
    ticket = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.WORK_STARTED, kind=kind)
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    return Task.objects.create(ticket=ticket, session=session, phase=phase)


class TestReviewerMissingLiveHead(TestCase):
    def test_missing_live_head_never_injects_a_local_full_diff(self) -> None:
        ticket = Ticket.objects.create(
            issue_url="https://github.com/example/repo/pull/8",
            role=Ticket.Role.REVIEWER,
            extra={"reviewed_sha": "a" * 40},
        )
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")

        with (
            patch("teatree.agents.phase_blocks.plan_for_task", return_value=None),
            patch("teatree.agents.phase_blocks._green_proof_binding_lines", return_value=()),
            patch("teatree.agents.phase_blocks.review_diff_brief_lines", side_effect=AssertionError("local diff")),
        ):
            lines = _reviewing_phase_lines(task)

        assert any("review_venue_limit" in line and "live head" in line for line in lines)


class TestPhaseSpecificLinesDispatch(TestCase):
    """``phase_specific_lines`` maps each canonical phase to exactly one block."""

    def test_unregistered_phase_carries_no_block(self) -> None:
        assert phase_specific_lines(_task("scoping"), []) == ()

    def test_shipping_queues_a_missing_step_and_records_none_itself(self) -> None:
        brief = "\n".join(phase_specific_lines(_task("shipping"), []))

        assert "PHASE: shipping — the steps before it" in brief
        assert "tasks create <ticket_id> --phase <phase>" in brief
        assert "visit-phase" not in brief
        assert "sub-agent" not in brief

    def test_shipping_is_told_what_a_refused_pull_request_leaves_it_to_do(self) -> None:
        brief = "\n".join(phase_specific_lines(_task("shipping"), []))

        assert "the PR is not open: say so in your result and stop" in brief
        assert "name no tool, command or id on it" in brief

    def test_registered_bughunt_fanout_is_always_rendered(self) -> None:
        lines = phase_specific_lines(_task("bughunt"), [])
        assert "PHASE: bughunt" in lines
        assert any("find-then-verify" in line and "N=3" in line for line in lines)

    def test_execution_phases_name_the_current_worker_and_their_command(self) -> None:
        for phase, command in (
            ("bughunt", "reproduce"),
            ("dogfood_smoke", "t3 dogfood overlay-provision-smoke"),
        ):
            with self.subTest(phase=phase):
                brief = "\n".join(phase_specific_lines(_task(phase), []))
                assert "current worker" in brief
                assert command in brief


class TestTheReviewerIsToldToGradeTheRubric(TestCase):
    """Nothing else grades the rubric, so an unbriefed reviewer leaves every merge refused.

    The brief teaches the ENVELOPE now, not the shell command. Prose that must be
    remembered across a long review is the failure mode the envelope path replaces:
    the reviewer returns `rubric_grades` beside its verdict and the orchestrator
    stamps them, so grading cannot be forgotten separately from verdicting.
    """

    def _reviewing_brief(self) -> str:
        return "\n".join(phase_specific_lines(_task("reviewing"), []))

    def test_the_reviewing_brief_asks_for_the_grades_in_the_envelope(self) -> None:
        brief = self._reviewing_brief()
        assert "rubric_grades" in brief
        assert "ordinal" in brief
        assert "text_hash" in brief
        assert "rationale" in brief

    def test_the_reviewing_brief_requires_every_criterion_graded(self) -> None:
        brief = self._reviewing_brief()
        assert "Grade every row except CARRIED" in brief
        assert "An ungraded RE-GRADE row records nothing" in brief
        assert "records nothing" in brief

    def test_the_reviewing_brief_says_a_pass_cites_a_test_and_a_fail_does_not(self) -> None:
        brief = self._reviewing_brief()
        assert "A PASS cites" in brief
        assert "a FAIL needs none" in brief

    def test_the_reviewing_brief_says_a_recorded_fail_is_a_finding_no_bypass_overrides(self) -> None:
        assert "no bypass overrides" in self._reviewing_brief()

    def test_the_reviewing_brief_sends_the_operator_seam_to_the_operator(self) -> None:
        # The shell command still exists and the phase still carries the shell, so a
        # reviewer that runs it grades OUTSIDE the atomic the recorder holds.
        brief = self._reviewing_brief()
        assert "do NOT run" in brief
        assert "ticket rubric-grade" in brief

    def test_the_reviewing_brief_keeps_the_findings_rule(self) -> None:
        assert ENVELOPE_FINDINGS_RULE in phase_specific_lines(_task("reviewing"), [])

    def test_the_reviewing_brief_names_the_blocking_standard_and_kind(self) -> None:
        brief = self._reviewing_brief()
        assert '"kind": "blocking"|"nit"' in brief
        assert "vacuous test" in brief
        assert "NIT" in brief

    def test_a_non_reviewing_brief_does_not_carry_it(self) -> None:
        assert "rubric_grades" not in "\n".join(phase_specific_lines(_task("coding"), []))

    def test_delta_review_uses_persisted_patch_instead_of_whole_branch_diff(self) -> None:
        head = "b" * 40
        ticket = Ticket.objects.create(
            issue_url="https://github.com/example/repo/pull/1",
            overlay="teatree",
            role=Ticket.Role.REVIEWER,
            extra={"reviewed_sha": head},
        )
        session = Session.objects.create(ticket=ticket, agent_id="reviewer")
        task = Task.objects.create(ticket=ticket, session=session, phase="reviewing")
        RoundMetric.objects.open(
            kind="review",
            ticket=ticket,
            subject=head,
            size=1,
            detail={
                "case": "delta",
                "prior_head": "a" * 40,
                "patch": "+fixed line\n",
                "delta_files": ["src/f.py"],
                "carried": [],
            },
        )

        with (
            patch("teatree.core.review.live_head.live_head_at", return_value=LiveHeadRead.of(head)),
            patch("teatree.agents.phase_blocks.review_diff_brief_lines", side_effect=AssertionError("whole diff")),
        ):
            brief = "\n".join(phase_specific_lines(task, []))

        assert "REVIEW CASE: delta since aaaaaaaaaaaa" in brief
        assert "+fixed line" in brief

    def test_every_phase_the_recorder_bills_for_coverage_is_shown_the_checklist(self) -> None:
        # The recorder refuses a verdict leaving a criterion ungraded, so a phase it bills
        # must be one whose brief names the criteria. Adding a phase to the recorder's set
        # without briefing it turns this red.
        for phase in ENVELOPE_VERDICT_PHASES:
            assert "rubric_grades" in "\n".join(phase_specific_lines(_task(phase), [])), phase

    def test_e2e_reviewing_is_billed_for_nothing_because_it_is_shown_nothing(self) -> None:
        assert "rubric_grades" not in "\n".join(phase_specific_lines(_task("e2e_reviewing"), []))


class TestTheReviewerBriefAgreesWithTheAntiVacuityRecorder(TestCase):
    def _brief_and_block(self) -> tuple[str, dict[str, object]]:
        brief = "\n".join(phase_specific_lines(_task("reviewing"), []))
        line = next(line for line in brief.splitlines() if line.startswith('  "anti_vacuity": '))
        return brief, json.loads(f"{{{line}}}")["anti_vacuity"]

    def test_the_shown_block_has_exactly_the_schema_keys(self) -> None:
        brief, block = self._brief_and_block()
        schema_properties = cast("JSONSchema", RESULT_JSON_SCHEMA["properties"])
        block_schema = cast("JSONSchema", schema_properties["anti_vacuity"])
        properties = cast("JSONSchema", block_schema["properties"])

        assert set(block) == set(properties)
        assert block["ac_coverage"] == "<one string: which change and which test covers each acceptance criterion>"
        assert block["proven_tests"] == ["<path/to/test_file.py::TestClass::test_name>"]
        assert "proven_tests" in brief
        assert "no_new_tests" in brief
        assert "any other key is dropped" in brief
        assert "revert-fix -> RED" not in brief
        assert "a `hold` owes none" in brief

    def test_the_shown_block_passes_the_recorder(self) -> None:
        _brief, block = self._brief_and_block()

        assert anti_vacuity_gap(block) == ""
        assert anti_vacuity_gap({**block, "proven_tests": [{"test": "x"}]})

    def test_a_hold_is_told_it_owes_no_anti_vacuity(self) -> None:
        brief = "\n".join(phase_specific_lines(_task("reviewing"), []))

        assert "a merge_safe maker review of shippable work cannot complete without it" in brief
        assert "a `hold` owes none" in brief

    def test_maker_review_includes_every_branch_change(self) -> None:
        brief = "\n".join(phase_specific_lines(_task("reviewing"), []))

        assert "Do a thorough code review of all changes on this ticket's branch" in brief


class TestThePlannerIsToldEveryCriterionGatesTheMerge(TestCase):
    """The merge gate needs every criterion PASS at the live head, so a post-merge one deadlocks it."""

    def test_the_planning_brief_keeps_post_merge_obligations_out_of_the_criteria(self) -> None:
        brief = "\n".join(phase_specific_lines(_task("planning"), []))
        assert "the ticket can merge" in brief
        assert "PASS at the PR head" in brief
        assert "post-merge plan step, never a criterion" in brief


class TestFixRecordDirective(TestCase):
    """The FixRecord directive is KIND-conditional, so a feature brief is unchanged."""

    def _brief(self, phase: str, kind: Ticket.Kind) -> str:
        return "\n".join(phase_specific_lines(_task(phase, kind=kind), []))

    def test_a_fix_ticket_coding_brief_names_every_field(self) -> None:
        brief = self._brief("coding", Ticket.Kind.FIX)
        assert "THIS IS A FIX TICKET" in brief
        for field in FIX_RECORD_FIELDS:
            assert field in brief

    def test_a_fix_ticket_debugging_brief_carries_it_too(self) -> None:
        assert "THIS IS A FIX TICKET" in self._brief("debugging", Ticket.Kind.FIX)

    def test_a_fix_brief_makes_no_failing_run_claim(self) -> None:
        for phase in ("coding", "debugging"):
            brief = "\n".join(phase_specific_lines(_task(phase, kind=Ticket.Kind.FIX), []))
            assert "THIS IS A FIX TICKET" in brief
            assert all(field in brief for field in FIX_RECORD_FIELDS)
            assert not any(term in brief for term in ("observed_red", "RED-first", "repro record-red", "revert-to-RED"))

    def test_a_feature_ticket_coding_brief_is_unchanged(self) -> None:
        feature = phase_specific_lines(_task("coding", kind=Ticket.Kind.FEATURE), [])
        assert all("fix_record" not in line for line in feature)

    def test_a_non_fixing_phase_carries_no_directive(self) -> None:
        assert "THIS IS A FIX TICKET" not in self._brief("reviewing", Ticket.Kind.FIX)

    def _review_brief_for_pr_owned_by(self, kind: Ticket.Kind) -> str:
        url = "https://github.com/o/r/pull/41"
        owner = Ticket.objects.create(role=Ticket.Role.AUTHOR, state=Ticket.State.REVIEW_REQUESTED, kind=kind)
        PullRequest.objects.create(ticket=owner, url=url, repo="o/r", iid="41")
        dispatch = AutoReviewDispatch.enqueue(slug="o/r", pr_id=41, head_sha="c" * 40, pr_url=url)
        assert dispatch is not None
        return "\n".join(phase_specific_lines(dispatch.task, []))

    def test_the_review_of_a_fix_pr_asks_for_the_record_with_merge_safe_and_no_failing_run_claim(self) -> None:
        brief = self._review_brief_for_pr_owned_by(Ticket.Kind.FIX)
        assert '"fix_record"' in brief
        assert "only with merge_safe" in brief
        assert all(field in brief for field in FIX_RECORD_FIELDS)
        assert not any(term in brief for term in ("observed_red", "RED-first", "repro record-red", "revert-to-RED"))

    def test_a_review_brief_asks_for_mutation_probes_only(self) -> None:
        for brief in (
            self._review_brief_for_pr_owned_by(Ticket.Kind.FIX),
            self._brief("reviewing", Ticket.Kind.FEATURE),
        ):
            assert "Run mutation probes by pinned node id with -n0." in brief
            assert "revert-to-RED" not in brief

    def test_an_issue_anchored_review_is_told_the_live_head_it_is_checked_against(self) -> None:
        live = "d" * 40
        owner = Ticket.objects.create(
            role=Ticket.Role.AUTHOR, state=Ticket.State.TESTED, issue_url="https://github.com/o/r/issues/40"
        )
        PullRequest.objects.create(ticket=owner, url="https://github.com/o/r/pull/41", repo="o/r", iid="41")
        task = Task.objects.create(
            ticket=owner, session=Session.objects.create(ticket=owner, agent_id="review"), phase="reviewing"
        )

        with patch("teatree.agents.phase_blocks.live_head_at", return_value=LiveHeadRead(sha=live, unreadable=False)):
            brief = "\n".join(phase_specific_lines(task, []))

        assert f"GREEN-PROOF BINDING: the head under review is {live}." in brief

    def test_the_review_of_a_feature_pr_carries_no_fix_record(self) -> None:
        assert "fix_record" not in self._review_brief_for_pr_owned_by(Ticket.Kind.FEATURE)


class TestPhaseTestSelection(TestCase):
    def test_testing_uses_the_diff_scoped_lane(self) -> None:
        brief = "\n".join(phase_specific_lines(_task("testing"), []))
        assert "TEST SELECTION" in brief
        assert "t3 tool affected-tests" in brief
        assert "bash dev/test-affected.sh" in brief
        assert "For overlay repos, use their playbook's wired runner" in brief
        assert "PHASE: testing — test selection" in brief

    def test_reviewing_scopes_mutation_and_reads_ci_at_the_head(self) -> None:
        brief = "\n".join(phase_specific_lines(_task("reviewing"), []))
        assert "t3 tool affected-tests" in brief
        assert "bash dev/test-affected.sh" in brief
        assert "For overlay repos, use their playbook's wired runner" in brief
        assert "node ids" in brief
        assert "check-runs" in brief


class TestTestingPhaseBranchCurrency(TestCase):
    """#2663: a testing dispatch carries the branch-currency verdict, and only it does."""

    _HEADER = "PHASE: testing — branch-currency preflight"

    def test_testing_carries_the_branch_currency_preflight(self) -> None:
        assert self._HEADER in phase_specific_lines(_task("testing"), [])

    def test_the_test_alias_resolves_to_the_same_block(self) -> None:
        assert self._HEADER in phase_specific_lines(_task("test"), [])

    def test_a_worktreeless_ticket_is_loud_rather_than_silently_empty(self) -> None:
        brief = "\n".join(phase_specific_lines(_task("testing"), []))

        assert "UNVERIFIED" in brief
        assert "no ticket worktree materialised at dispatch" in brief

    def test_other_phases_are_unchanged(self) -> None:
        for phase in ("coding", "reviewing", "shipping", "planning"):
            assert self._HEADER not in "\n".join(phase_specific_lines(_task(phase), []))


class TestIntakeSurveyJson(TestCase):
    """The survey substring the byte-budget pass re-derives to truncate.

    ``_enforce_context_budget`` re-derives it to locate the exact block to
    elide, so it must render byte-identically to what the planner block
    embedded — a divergence would make the budget pass truncate nothing.
    """

    def test_no_recorded_survey_renders_empty(self) -> None:
        assert intake_survey_json(_task("planning")) == ""

    def test_recorded_survey_renders_deterministic_json(self) -> None:
        task = _task("planning")
        LandscapeArtifact.record(ticket=task.ticket, survey={"b": 2, "a": 1}, recorded_by="t3:intake")

        assert intake_survey_json(task) == '{"a": 1, "b": 2}'

    def test_planner_block_embeds_the_same_string(self) -> None:
        task = _task("planning")
        LandscapeArtifact.record(ticket=task.ticket, survey={"prs": []}, recorded_by="t3:intake")

        assert intake_survey_json(task) in phase_specific_lines(task, [])

    def test_planning_brief_names_fix_first_action_and_evidence(self) -> None:
        task = _task("planning")
        survey = {
            "fix_first": {
                "defects": [{"issue": "https://github.com/owner/repo/issues/1", "title": "fix: fault"}],
                "stuck": [{"ticket": 8, "state": "tested"}],
            }
        }
        LandscapeArtifact.record(ticket=task.ticket, survey=survey, recorded_by="t3:intake")

        lines = phase_specific_lines(task, [])

        assert "https://github.com/owner/repo/issues/1" in intake_survey_json(task)
        assert '"ticket": 8' in intake_survey_json(task)
        assert any("Rule 6" in line and "defer or split" in line for line in lines)
        assert any("list red or flaky gates" in line for line in lines)


class TestEmbeddedIntakeSurveyJson(TestCase):
    """Only the phase that EMBEDS the survey offers it to the byte-budget pass.

    The pass truncates by exact-substring replace, so a survey handed to it for
    a phase whose block never embedded it is a phantom that can reclaim nothing.
    This is the gate that keeps the two in step — whichever phases
    ``_PHASE_BLOCK_BUILDERS`` grows, a survey is offered iff it is in the text.
    """

    def _recorded(self, phase: str) -> Task:
        task = _task(phase)
        LandscapeArtifact.record(ticket=task.ticket, survey={"a": 1}, recorded_by="t3:intake")
        return task

    def test_planning_offers_the_string_its_block_embeds(self) -> None:
        task = self._recorded("planning")

        assert embedded_intake_survey_json(task) == intake_survey_json(task)
        assert embedded_intake_survey_json(task) in phase_specific_lines(task, [])

    def test_a_phase_that_does_not_embed_the_survey_offers_nothing(self) -> None:
        for phase in ("coding", "testing", "reviewing", "shipping"):
            with self.subTest(phase=phase):
                task = self._recorded(phase)

                assert embedded_intake_survey_json(task) == ""
                assert intake_survey_json(task) not in phase_specific_lines(task, [])


class TestEnvelopeVerdictPhasesIsExactlyWhatTheBriefTeaches(TestCase):
    """The pre-dispatch gate refuses on a head only the ENVELOPE path needs.

    The set is derived from the brief and pinned here rather than remembered.
    """

    #: The directive ``_REVIEW_VERDICT_RETURN_LINES`` opens with — present iff the brief
    #: asks for the envelope the orchestrator must record server-side.
    _RETURN_DIRECTIVE = "RECORD YOUR VERDICT BY RETURNING IT"

    def test_reviewer_brief_keeps_head_refusal_and_one_live_head_retry(self) -> None:
        brief = "\n".join(phase_specific_lines(_task("reviewing"), []))
        assert "A verdict for another head is REFUSED" in brief
        assert '"review_head_mismatch": {"observed_sha":' in brief
        assert "without review_verdict or owner question" in brief
        assert "Factory retries once at the live head" in brief
        assert "Missing `reviewed_sha` is REFUSED" in brief

    def _phases_briefed_for_the_envelope(self) -> set[str]:
        return {
            phase
            for phase in CANONICAL_PHASES
            if self._RETURN_DIRECTIVE in "\n".join(phase_specific_lines(_task(phase), []))
        }

    def test_the_gated_set_is_exactly_the_briefed_set(self) -> None:
        assert self._phases_briefed_for_the_envelope() == set(ENVELOPE_VERDICT_PHASES)

    def test_e2e_review_owes_no_rubric_so_it_stays_outside_it(self) -> None:
        assert "e2e_reviewing" not in ENVELOPE_VERDICT_PHASES

    def test_no_module_binds_a_second_name_to_the_rubric_graded_set(self) -> None:
        aliases = [
            path
            for path, tree in every_src_module()
            for node in ast.walk(tree)
            if _names_again(node, "ENVELOPE_VERDICT_PHASES")
        ]
        assert aliases == []


class TestAnsweringWorkItemBlock(TestCase):
    """The ``work_item`` mandate reaches the brief only on a task that owes one."""

    def _answering_task(self, *, implies_work: bool) -> Task:
        ticket = Ticket.objects.create(
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.WORK_STARTED,
            extra={"slack_answer": {"slack_ts": "1.0", "question": "q", "implies_work": implies_work}},
        )
        session = Session.objects.create(ticket=ticket, agent_id="answering")
        return Task.objects.create(ticket=ticket, session=session, phase="answering")

    def test_a_work_implying_request_is_told_to_return_a_work_item(self) -> None:
        lines = phase_specific_lines(self._answering_task(implies_work=True), [])

        assert any("work_item" in line for line in lines), (
            "the phase refuses a missing work_item but the brief never asked for one"
        )

    def test_an_ordinary_question_is_not_asked_for_one(self) -> None:
        lines = phase_specific_lines(self._answering_task(implies_work=False), [])

        assert not any("work_item" in line for line in lines)

    def test_only_the_ticket_overlay_adds_work_item_lines(self) -> None:
        class ExtendedMetadata(MetadataHooks):
            def work_item_return_lines(self) -> tuple[str, ...]:
                return ("Offer the optional routing key.",)

        first = self._answering_task(implies_work=True)
        first.ticket.overlay = "extended"
        first.ticket.save(update_fields=["overlay"])
        second = self._answering_task(implies_work=True)
        second.ticket.overlay = "ordinary"
        second.ticket.save(update_fields=["overlay"])

        def resolve(ticket: Ticket) -> SimpleNamespace:
            metadata = ExtendedMetadata() if ticket.overlay == "extended" else MetadataHooks()
            return hooked(SimpleNamespace(), metadata)

        with patch("teatree.agents.answering_phase_block.get_overlay_for_ticket", side_effect=resolve):
            extended = phase_specific_lines(first, [])
            ordinary = phase_specific_lines(second, [])
        assert "Offer the optional routing key." in extended
        assert "Offer the optional routing key." not in ordinary

    def test_empty_ticket_overlay_keeps_base_work_item_lines_without_loading_overlay(self) -> None:
        task = self._answering_task(implies_work=True)
        assert task.ticket.overlay == ""
        with patch("teatree.agents.answering_phase_block.get_overlay_for_ticket") as resolve:
            lines = phase_specific_lines(task, [])
        resolve.assert_not_called()
        assert any("work_item" in line for line in lines)

    def test_raising_overlay_hook_keeps_the_base_brief(self) -> None:
        class RaisingMetadata(MetadataHooks):
            def work_item_return_lines(self) -> tuple[str, ...]:
                raise RuntimeError

        task = self._answering_task(implies_work=True)
        task.ticket.overlay = "raising"
        task.ticket.save(update_fields=["overlay"])
        overlay = hooked(SimpleNamespace(), RaisingMetadata())
        with patch("teatree.agents.answering_phase_block.get_overlay_for_ticket", return_value=overlay):
            lines = phase_specific_lines(task, [])
        assert any("work_item" in line for line in lines)


class TestReviewingBriefAssignsTheIdentity(TestCase):
    """#2663: the brief names the identity, instead of asking the agent to invent one."""

    _PR_ID = 4658

    def _reviewing_brief(self, *, issue_url: str) -> str:
        ticket = Ticket.objects.create(issue_url=issue_url, role=Ticket.Role.REVIEWER, state=Ticket.State.WORK_STARTED)
        session = Session.objects.create(ticket=ticket, agent_id="reviewing")
        task = Task.objects.create(ticket=ticket, session=session, phase="reviewing")
        return "\n".join(phase_specific_lines(task, []))

    def test_a_pr_backed_review_is_handed_the_literal_not_a_template(self) -> None:
        brief = self._reviewing_brief(issue_url=f"https://github.com/souliane/teatree/pull/{self._PR_ID}")
        assert f'"reviewer_identity": "{assigned_reviewer_identity(self._PR_ID)}"' in brief
        assert "<pr-or-task-id>" not in brief

    def test_the_brief_says_the_value_is_assigned_not_chosen(self) -> None:
        brief = self._reviewing_brief(issue_url=f"https://github.com/souliane/teatree/pull/{self._PR_ID}")
        assert "ASSIGNED" in brief

    def test_a_review_answerable_for_no_pr_keeps_the_template(self) -> None:
        # Control: nothing to derive an identity from, so the self-naming instruction stays.
        brief = self._reviewing_brief(issue_url="https://github.com/souliane/teatree/issues/2663")
        assert REVIEWER_IDENTITY_INSTRUCTION in brief


class TestReviewingGreenProofBinding(TestCase):
    """A reviewing brief binds `verify-gates` to the head, so it cannot grade the default branch."""

    _HEAD = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"

    def _reviewer_task(self, *, issue_url: str, reviewed_sha: str) -> Task:
        ticket = Ticket.objects.create(
            role=Ticket.Role.REVIEWER,
            state=Ticket.State.WORK_STARTED,
            issue_url=issue_url,
            extra={"reviewed_sha": reviewed_sha} if reviewed_sha else {},
        )
        session = Session.objects.create(ticket=ticket, agent_id="reviewing")
        return Task.objects.create(ticket=ticket, session=session, phase="reviewing")

    def _brief(self, **kwargs: str) -> str:
        head = kwargs["reviewed_sha"]
        with (
            patch("teatree.core.review.live_head.live_head_at", return_value=LiveHeadRead.of(head)),
            patch("teatree.agents.phase_blocks.live_head_at", return_value=LiveHeadRead.of(head)),
        ):
            return "\n".join(phase_specific_lines(self._reviewer_task(**kwargs), []))

    def test_brief_names_the_head_and_the_expect_sha_command(self) -> None:
        brief = self._brief(issue_url="https://github.com/o/r/pull/42", reviewed_sha=self._HEAD)
        assert f"GREEN-PROOF BINDING: the head under review is {self._HEAD}." in brief
        assert f"t3 tool verify-gates --expect-sha {self._HEAD}" in brief
        assert "https://github.com/o/r/pull/42" in brief

    def test_brief_checks_out_under_a_shipped_disposable_root(self) -> None:
        brief = self._brief(issue_url="https://github.com/o/r/pull/42", reviewed_sha=self._HEAD)
        assert f"t3 review checkout https://github.com/o/r/pull/42 --sha {self._HEAD} --base-dir /var/tmp" in brief
        base_dir = brief.split("--base-dir ", 1)[1].split()[0]
        with patch.dict(os.environ):
            os.environ.pop(DISPOSABLE_ROOTS_ENV, None)
            assert checkout_roots().refusal(Path(base_dir)) == ""

    def test_brief_names_the_forge_check_runs_as_the_merge_authority(self) -> None:
        assert "check-runs" in self._brief(issue_url="https://github.com/o/r/pull/42", reviewed_sha=self._HEAD)

    def test_no_recorded_head_carries_no_binding(self) -> None:
        assert "GREEN-PROOF BINDING" not in self._brief(issue_url="https://github.com/o/r/pull/42", reviewed_sha="")

    def test_a_ticket_answerable_for_no_pull_request_carries_no_binding(self) -> None:
        assert "GREEN-PROOF BINDING" not in self._brief(
            issue_url="https://github.com/o/r/issues/42", reviewed_sha=self._HEAD
        )

    def test_a_coding_brief_carries_no_binding(self) -> None:
        assert "GREEN-PROOF BINDING" not in "\n".join(phase_specific_lines(_task("coding"), []))
