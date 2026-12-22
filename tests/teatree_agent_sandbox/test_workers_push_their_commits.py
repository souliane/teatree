"""A worker's commits reach its ticket branch on the forge in any state of review; only safety checks refuse a push."""

import ast
import os
from dataclasses import replace
from functools import cache
from io import StringIO
from pathlib import Path
from typing import TYPE_CHECKING
from unittest.mock import Mock, patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase
from django.utils import timezone
from django_tasks_db.models import DBTaskResult

from teatree.agent_sandbox import slot_hooks
from teatree.agent_sandbox.placement import NoIdleSlotError, SeatWaitError, SlotLostMidRunError
from teatree.agents.interrupted_work import keep_interrupted_work
from teatree.agents.unpublished_work import prepare_publication, stamp_publication
from teatree.core.answering.appliers import apply_answered
from teatree.core.forge_pr_probe import PrProbe
from teatree.core.forge_push import PushOutcome, push_branch
from teatree.core.forge_push_verdict import CredentialSource, PushFailure
from teatree.core.merge.errors import MergeAwaitingError
from teatree.core.merge.ticket_gates import assert_ticket_scoped_gates
from teatree.core.modelkit.question_card import CardOption
from teatree.core.models import PendingChatInjection, Session, Task, TaskAttempt, Ticket, Worktree
from teatree.core.models.deferred_question import DeferredQuestion, DeferredQuestionAudit
from teatree.core.models.errors import InvalidTransitionError
from teatree.core.models.task import UNPUBLISHED_CHECKOUT_KEY
from teatree.core.models.ticket_status import pr_open_hold, record_ship_checks
from teatree.core.overlay_loader import get_overlay
from teatree.core.push.fast_push import FastPusher, FastPushOutcome
from teatree.core.push.pr_withheld import CI_DEFINITION_PR_SKIP
from teatree.core.runners.ship import ShipExecutor
from teatree.forge_writer.rules.push import CiFindings
from teatree.forge_writer.rules.push_arguments import rescue_refs
from teatree.loop.question_binding import BoundAnswer, apply_bound_answer, bind_reply
from teatree.loop.question_binding_outcomes import TypedIn
from teatree.loop.queue_drain import drain_ready_batch
from teatree.owner_asks import option_reading
from teatree.started_tickets import ci_definition, push_asks, push_job, recovery
from teatree.utils.env import RUN_TASK_ENV
from teatree.utils.pr_ref import PrRef
from tests._forge_rules_git_kit import CI_FILE, RULED_URL, Forge, build_forge, report_the_forge_address
from tests._stranded_fixtures import (
    BRANCH,
    OpenMergeRequest,
    Slot,
    e2e_task,
    git,
    held,
    push_jobs,
    record_checkout,
    record_open_merge_request,
    route_worker_pushes,
    run_worker,
    scanner_finding,
    stand_no_worker_up,
)
from tests.conformance._src_tree import parsed_file
from tests.teatree_core._self_review_helpers import completed_self_review
from tests.teatree_owner_asks.test_hook_typed_option_answers import reader as instruction_reader
from tests.teatree_started_tickets.test_started_tickets import _OVERLAY, _outcome_of, _started

if TYPE_CHECKING:
    from teatree.agents.result_schema import AgentResultBlob

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_INTERRUPTED_JOB = ".push_interrupted_work"
_CRASH = "RuntimeError: the harness stopped answering"


def _finished(ticket: Ticket, phase: str) -> Task:
    task = Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket, agent_id=phase),
        phase=phase,
        status=Task.Status.COMPLETED,
    )
    result: AgentResultBlob = {}
    stamp_publication(task, result, prepare_publication(task, phase=phase))
    TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=0, result=result)
    return task


def _crashed(ticket: Ticket) -> Task:
    task = Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket, agent_id="coding"),
        phase="coding",
        status=Task.Status.FAILED,
    )
    TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=1, error=_CRASH)
    return task


def _queued_branches() -> list[str]:
    jobs = DBTaskResult.objects.filter(task_path__endswith=_INTERRUPTED_JOB)
    return [request["branch"] for job in jobs for request in job.args_kwargs["args"][1]]


class TestACommitReachesTheForgeBeforeAnyReview(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.root = tmp_path
        self.slot = Slot.build(tmp_path)
        self.monkeypatch = monkeypatch
        stand_no_worker_up(tmp_path, monkeypatch)
        monkeypatch.delenv(RUN_TASK_ENV, raising=False)

    def _swept_then_pushed(self, number: int, state: str) -> None:
        ticket = held(self.slot, number, state)

        assert _outcome_of(ticket).kind == "stranded"
        run_worker()
        assert self.slot.origin_head == self.slot.local_head

        _outcome_of(ticket)

        ticket.refresh_from_db()
        assert ticket.state not in {Ticket.State.WORK_STARTED, Ticket.State.PLAN_RECORDED}
        assert "reopened_from" not in ticket.extra

    def test_the_sweep_pushes_a_coded_ticket_with_no_merge_request(self) -> None:
        self._swept_then_pushed(2100, Ticket.State.CODED)

    def test_the_sweep_pushes_a_tested_ticket_with_no_merge_request(self) -> None:
        self._swept_then_pushed(2101, Ticket.State.TESTED)

    def test_a_finished_coding_run_pushes_its_branch_and_testing_starts_once_it_landed(self) -> None:
        ticket = held(self.slot, 2103, Ticket.State.PLAN_RECORDED)

        task = _finished(ticket, "coding")
        keep_interrupted_work(task, after_attempt=0)
        task._apply_phase_transition()

        assert BRANCH in _queued_branches()
        assert not ticket.tasks.filter(phase="testing").exists()
        drain_ready_batch(max_jobs=10)
        assert self.slot.origin_head == self.slot.local_head
        assert UNPUBLISHED_CHECKOUT_KEY not in Ticket.objects.get(pk=ticket.pk).extra
        assert ticket.tasks.filter(phase="testing").exists()

    def test_a_failed_run_pushes_its_commits_and_never_a_credential_shaped_file_it_left_uncommitted(self) -> None:
        ticket = held(self.slot, 2104, Ticket.State.PLAN_RECORDED)
        (self.slot.path / "local.env").write_text("api_" + "token=" + "Zq7" * 8 + "\n")

        keep_interrupted_work(_crashed(ticket), after_attempt=0)
        drain_ready_batch(max_jobs=10)

        assert self.slot.origin_head == self.slot.local_head
        rescued = git("for-each-ref", "--format=%(objectname)", rescue_refs(), cwd=self.slot.origin)
        assert rescued.split() == [self.slot.local_head]
        assert "local.env" not in git("log", "--all", "--name-only", "--format=", cwd=self.slot.origin)

    def test_the_manual_publish_pushes_every_repo_of_a_ticket_no_review_has_seen_and_names_each_head(self) -> None:
        ticket = held(self.slot, 2105, Ticket.State.TESTED)
        other = Slot.build(self.root, repo="another-repo")
        other.commit("labels.txt")
        record_checkout(ticket, other, repo="another-repo")
        printed = StringIO()

        with OpenMergeRequest().served():
            call_command("started_tickets", "publish", str(ticket.pk), stdout=printed)

        assert self.slot.local_head != other.local_head
        for slot in (self.slot, other):
            assert slot.origin_head == slot.local_head
            assert f"pushed {BRANCH} {slot.local_head}" in printed.getvalue()

    def test_a_push_job_queued_for_an_unreviewed_ticket_lands(self) -> None:
        ticket = held(self.slot, 2106, Ticket.State.CODED)
        request = push_job.Request(path=str(self.slot.path), branch=BRANCH, sha=self.slot.local_head)

        [pushed] = push_job.push_now(ticket.pk, [request])["pushes"]

        assert pushed["landed"] is True
        assert self.slot.origin_head == self.slot.local_head

    def test_a_committed_value_gitleaks_reports_is_refused_and_nothing_reaches_the_remote(self) -> None:
        ticket = held(self.slot, 2109, Ticket.State.CODED)
        token = scanner_finding()
        (self.slot.path / "notes.txt").write_text(f"{token}\n")
        git("add", "notes.txt", cwd=self.slot.path)
        git("commit", "-q", "-m", "notes", cwd=self.slot.path)
        request = push_job.Request(path=str(self.slot.path), branch=BRANCH, sha=self.slot.local_head)

        [pushed] = push_job.push_now(ticket.pk, [request])["pushes"]

        assert pushed["landed"] is False
        assert "notes.txt" in pushed["detail"]
        assert token not in pushed["detail"]
        assert self.slot.origin_head != self.slot.local_head

    @pytest.mark.usefixtures("self_reviewed_ship_head")
    def test_a_run_publishes_its_own_ticket_and_is_refused_for_another_ones(self) -> None:
        own = held(self.slot, 2107, Ticket.State.TESTED)
        record_open_merge_request(own)
        other_slot = Slot.build(self.root, repo="another-repo")
        other = held(other_slot, 2108, Ticket.State.TESTED)
        self.monkeypatch.setenv(RUN_TASK_ENV, str(e2e_task(own).pk))

        with OpenMergeRequest().served(), pytest.raises(CommandError, match="not the ticket of the run"):
            call_command("started_tickets", "publish", str(other.pk))
        assert other_slot.origin_head != other_slot.local_head

        with OpenMergeRequest().served():
            call_command("started_tickets", "publish", str(own.pk), stdout=StringIO())
        assert self.slot.origin_head == self.slot.local_head

    def test_a_run_publishing_onto_its_open_request_waits_for_the_review_of_that_head(self) -> None:
        own = held(self.slot, 2109, Ticket.State.PR_OPENED)
        record_open_merge_request(own)
        self.monkeypatch.setenv(RUN_TASK_ENV, str(e2e_task(own).pk))

        said = StringIO()
        with OpenMergeRequest().served():
            call_command("started_tickets", "publish", str(own.pk), stdout=said)
        assert "waits for its ticket's review of that head" in said.getvalue()
        assert self.slot.origin_head != self.slot.local_head
        assert own.tasks.filter(phase="reviewing", status=Task.Status.PENDING).exists()

        completed_self_review(own, "merge_safe", reviewed_sha=self.slot.local_head)
        with OpenMergeRequest().served():
            call_command("started_tickets", "publish", str(own.pk), stdout=StringIO())
        assert self.slot.origin_head == self.slot.local_head


_ADMIN = "operator:00000001-0000-4000-8000-000000000001"
_CI_BRANCH = "factory/2120-ci"


class TestABranchThatChangesTheCiDefinition(TestCase):
    """Every caller of ``push_branch`` meets the same check: a CI definition is asked about, never silently run."""

    @pytest.fixture(autouse=True)
    def _build_forge(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.forge = build_forge(tmp_path)
        self.shim_directory = tmp_path / "guard-shim"
        self.monkeypatch = monkeypatch
        route_worker_pushes(self.forge, tmp_path, monkeypatch)
        report_the_forge_address(monkeypatch)
        self.options = tmp_path / "push-options.txt"
        hook = self.forge.remote / "hooks" / "pre-receive"
        hook.write_text(f'#!/bin/sh\necho "$GIT_PUSH_OPTION_COUNT:$GIT_PUSH_OPTION_0" > {self.options}\n')
        hook.chmod(0o755)
        self.forge.git("config", "receive.advertisePushOptions", "true", cwd=self.forge.remote)
        self.forge.checkout_new(_CI_BRANCH)

    def setUp(self) -> None:
        super().setUp()
        self.ticket = _started(2120, state=Ticket.State.SELF_REVIEWED)
        Worktree.objects.create(
            ticket=self.ticket,
            overlay=_OVERLAY,
            repo_path="example-product",
            branch=_CI_BRANCH,
            extra={"worktree_path": str(self.forge.clone)},
        )

    def _push(self) -> PushOutcome:
        self.options.unlink(missing_ok=True)
        return push_branch(repo=str(self.forge.clone), branch=_CI_BRANCH)

    def _skipped(self) -> bool:
        return self.options.exists() and self.options.read_text().strip() == "1:ci.skip"

    def _cards(self) -> list[DeferredQuestion]:
        return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=ci_definition.CI_PREFIX).order_by("pk"))

    def _answer(self, card: DeferredQuestion, label: str) -> int:
        answered = card.apply_answer(label, resolved_via=DeferredQuestion.ResolvedVia.OPERATOR)
        DeferredQuestionAudit.objects.create(
            question=answered, action="answered", answer_text=label, resolver_id=_ADMIN
        )
        return apply_answered(question_ids=[card.pk])

    def _hold(self) -> str:
        return pr_open_hold(Ticket.objects.get(pk=self.ticket.pk))

    def test_the_branch_is_pushed_without_a_pipeline_and_its_merge_request_waits_behind_one_card(self) -> None:
        self.forge.commit(CI_FILE, "stages: [deploy]\n")

        first = self._push()
        assert first.ok, first.detail
        assert self._skipped()
        assert self._push().ok
        [card] = self._cards()
        assert [option.label for option in CardOption.parse_all(card.options_json)] == [
            ci_definition.APPROVE,
            ci_definition.DIFFERENT_APPROACH,
        ]
        assert CI_FILE in card.evidence["quoted"]
        assert CI_FILE not in card.question
        assert CI_FILE in card.evidence["exhibit"]
        self.ticket.refresh_from_db()
        assert _outcome_of(self.ticket).kind == "waiting"
        with pytest.raises(InvalidTransitionError, match="waits for"):
            self.ticket.schedule_shipping()
        checkout = Worktree(ticket=self.ticket, repo_path=str(self.forge.clone), branch=_CI_BRANCH)
        refused = ShipExecutor(self.ticket)._refusal_before_outward_write(self.ticket, Mock(), checkout)
        assert refused is not None
        assert "waits for" in refused.detail

    @pytest.mark.usefixtures("self_reviewed_ship_head")
    def test_no_merge_path_merges_while_the_hold_stands(self) -> None:
        pull_request = record_open_merge_request(self.ticket)
        self.forge.commit(CI_FILE, "stages: [deploy]\n")
        self._push()

        with pytest.raises(MergeAwaitingError, match="waits for"):
            assert_ticket_scoped_gates(PrRef(pull_request.repo, int(pull_request.iid)), head_sha="a" * 40)

    def test_an_approval_covers_exactly_the_content_it_saw(self) -> None:
        self.forge.commit(CI_FILE, "stages: [deploy]\n")
        self._push()
        [card] = self._cards()

        assert self._answer(card, ci_definition.APPROVE) == 1

        assert self._hold() == ""
        assert self.ticket.tasks.filter(phase="shipping").exists()
        self.forge.commit("src/b.py", "b = 2\n")
        assert self._push().ok
        assert not self._skipped()
        assert len(self._cards()) == 1
        self.forge.commit(CI_FILE, "stages: [deploy, extra]\n")
        assert self._push().ok
        assert self._skipped()
        assert len(self._cards()) == 2
        assert self._hold()

    @pytest.mark.usefixtures("self_reviewed_ship_head")
    def test_a_branch_whose_merge_request_is_open_is_not_pushed_until_the_admins_approve(self) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(state=Ticket.State.PR_OPENED)
        record_open_merge_request(self.ticket)
        before = self.forge.remote_state()
        self.forge.commit(CI_FILE, "stages: [deploy]\n")

        refused = self._push()

        assert refused.failure is PushFailure.GATE_REFUSED
        assert "asked about the CI definition change" in refused.detail
        assert self.forge.remote_state() == before
        [card] = self._cards()
        assert self._answer(card, ci_definition.APPROVE) == 1
        run_worker()
        assert self.forge.remote_state() != before
        assert not self._skipped()

    def test_a_different_approach_keeps_the_merge_request_closed_until_a_push_no_longer_changes_the_ci_definition(
        self,
    ) -> None:
        Ticket.objects.filter(pk=self.ticket.pk).update(state=Ticket.State.TESTED)
        self.forge.commit(CI_FILE, "stages: [deploy]\n")
        self._push()
        [card] = self._cards()

        assert self._answer(card, ci_definition.DIFFERENT_APPROACH) == 1

        assert self._hold()
        ci_definition.chase(Ticket.objects.get(pk=self.ticket.pk))
        assert self._push().ok
        assert self._cards() == [card]
        assert "CI definition change" in Ticket.objects.get(pk=self.ticket.pk).context
        assert self.ticket.tasks.filter(phase="coding").exists()
        self.forge.git("reset", "-q", "--hard", "master")
        self.forge.commit("src/b.py", "b = 2\n")
        assert push_branch(repo=str(self.forge.clone), branch=_CI_BRANCH, force_with_lease=True).ok
        assert self._hold() == ""
        assert not DeferredQuestion.pending().filter(dedupe_marker__startswith=ci_definition.CI_PREFIX).exists()

    def test_the_merge_request_description_says_so_in_one_line(self) -> None:
        self.forge.commit(CI_FILE, "stages: [deploy]\n")
        self._push()
        self.ticket.refresh_from_db()
        overlay = get_overlay(_OVERLAY)

        once = overlay.finalize_description("Body", ticket=self.ticket, repo="example/other")
        twice = overlay.finalize_description(once, ticket=self.ticket, repo="example/other")

        assert twice == once
        assert [line for line in once.splitlines() if CI_FILE in line] == [
            f"This branch changes the CI definition file(s) {CI_FILE}."
        ]

    def test_a_ci_definition_nobody_could_read_is_asked_about_per_head(self) -> None:
        unreadable = CiFindings(unverified="the forge answered no CI path")
        with patch.object(ci_definition, "ci_findings", return_value=unreadable):
            first = self._push()
            self.forge.commit("src/b.py", "b = 2\n")
            second = self._push()

        assert first.ok
        assert second.ok
        assert self._skipped()
        assert len(self._cards()) == 2
        assert len(DeferredQuestion.pending().filter(dedupe_marker__startswith=ci_definition.CI_PREFIX)) == 1

    def test_an_approval_the_rules_cannot_verify_lasts_until_the_ci_files_change(self) -> None:
        self.forge.git("checkout", "-q", "master")
        self.forge.commit(CI_FILE, "include:\n  - local: 'ci/extra.yml'\n")
        self.forge.commit("ci/extra.yml", "stages: [build]\n")
        self.forge.git("push", "-q", "origin", "master")
        self.forge.git("checkout", "-q", "-B", _CI_BRANCH, "master")
        self.forge.commit("src/b.py", "b = 2\n")
        assert self._push().ok
        assert self._skipped()
        [card] = self._cards()
        assert self._answer(card, ci_definition.APPROVE) == 1

        self.forge.commit("src/c.py", "c = 3\n")
        assert self._push().ok
        assert not self._skipped()
        self.forge.git("checkout", "-q", "master")
        self.forge.commit("src/d.py", "d = 4\n")
        self.forge.git("push", "-q", "origin", "master")
        self.forge.git("checkout", "-q", _CI_BRANCH)
        self.forge.git("merge", "-q", "--no-edit", "master")
        assert self._push().ok
        assert not self._skipped()
        assert self._cards() == [card]

        self.forge.commit("ci/extra.yml", "stages: [build, deploy]\n")
        assert self._push().ok
        assert self._skipped()
        assert len(self._cards()) == 2
        assert self._hold()

    def test_an_approval_ends_when_a_child_pipeline_or_a_protected_file_outside_the_includes_changes(self) -> None:
        self.forge.git("checkout", "-q", "master")
        self.forge.commit(CI_FILE, "include:\n  - local: 'ci/extra.yml'\n")
        self.forge.commit("ci/extra.yml", "deploy:\n  trigger:\n    include: ci/child.yml\n")
        self.forge.commit("ci/child.yml", "stages: [deploy]\n")
        self.forge.commit("ci/deploy.yml", "stages: [deploy]\n")
        self.forge.git("push", "-q", "origin", "master")
        self.forge.git("checkout", "-q", "-B", _CI_BRANCH, "master")
        self.forge.commit("src/b.py", "b = 2\n")
        assert self._push().ok
        [card] = self._cards()
        assert self._answer(card, ci_definition.APPROVE) == 1

        self.forge.commit("ci/child.yml", "stages: [deploy, verify]\n")
        assert self._push().ok
        assert self._skipped()
        [_, child] = self._cards()
        assert self._answer(child, ci_definition.APPROVE) == 1
        self.forge.commit("ci/deploy.yml", "stages: [deploy, verify]\n")
        assert self._push().ok
        assert self._skipped()
        assert len(self._cards()) == 3

    def _default_branch_ci(self, files: dict[str, str]) -> None:
        self.forge.git("checkout", "-q", "master")
        for path, text in files.items():
            self.forge.commit(path, text)
        self.forge.git("push", "-q", "origin", "master")
        self.forge.git("checkout", "-q", "-B", _CI_BRANCH, "master")
        self.forge.commit("src/b.py", "b = 2\n")

    def _approved_then_child_changed(self, extra: str) -> None:
        self._default_branch_ci(
            {CI_FILE: "include:\n  - local: 'ci/extra.yml'\n", "ci/extra.yml": extra, "ci/child.yml": "stages: [a]\n"}
        )
        assert self._push().ok
        assert self._skipped()
        [card] = self._cards()
        assert self._answer(card, ci_definition.APPROVE) == 1
        self.forge.commit("src/c.py", "c = 3\n")
        assert self._push().ok
        assert not self._skipped()
        self.forge.commit("ci/child.yml", "stages: [a, b]\n")
        assert self._push().ok
        assert self._skipped()
        assert len(self._cards()) == 2

    def test_a_child_pipeline_file_the_protected_list_omits_leaves_the_default_branch_unverified(self) -> None:
        self._default_branch_ci(
            {
                CI_FILE: "include:\n  - local: 'ci/deploy.yml'\n",
                "ci/deploy.yml": "deploy:\n  trigger:\n    include: ci/child.yml\n",
                "ci/child.yml": "stages: [deploy]\n",
            }
        )
        assert self._push().ok
        assert self._skipped()
        [card] = self._cards()
        assert "ci/child.yml" in card.evidence["exhibit"]
        assert self._answer(card, ci_definition.APPROVE) == 1
        self.forge.commit("src/c.py", "c = 3\n")
        assert self._push().ok
        assert not self._skipped()
        self.forge.commit("ci/child.yml", "stages: [deploy, other]\n")
        assert self._push().ok
        assert self._skipped()
        assert len(self._cards()) == 2

    def test_a_child_pipeline_after_a_commented_trigger_key_is_hashed(self) -> None:
        self._approved_then_child_changed("deploy:\n  trigger: # the child pipeline\n    include: ci/child.yml\n")

    def test_a_child_pipeline_under_a_quoted_include_key_is_hashed(self) -> None:
        self._approved_then_child_changed('deploy:\n  trigger:\n    "include": ci/child.yml\n')

    def _no_approval_carries_over(self, extra: str) -> None:
        self._default_branch_ci(
            {CI_FILE: "include:\n  - local: 'ci/extra.yml'\n", "ci/extra.yml": extra, "ci/child.yml": "stages: [a]\n"}
        )
        assert self._push().ok
        [card] = self._cards()
        assert self._answer(card, ci_definition.APPROVE) == 1
        self.forge.commit("src/c.py", "c = 3\n")

        assert self._push().ok

        assert self._skipped()
        assert len(self._cards()) == 2

    def test_a_child_pipeline_named_through_an_alias_keeps_every_approval_to_its_head(self) -> None:
        self._no_approval_carries_over(".child: &child\n  include: ci/child.yml\ndeploy:\n  trigger: *child\n")

    def test_a_child_pipeline_named_through_a_reference_keeps_every_approval_to_its_head(self) -> None:
        self._no_approval_carries_over(
            "deploy:\n  trigger: !reference [.child, trigger]\n.child:\n  trigger:\n    include: ci/child.yml\n"
        )

    def test_a_child_pipeline_merged_in_with_a_merge_key_keeps_every_approval_to_its_head(self) -> None:
        self._no_approval_carries_over(".child: &child\n  include: ci/child.yml\ndeploy:\n  trigger:\n    <<: *child\n")

    def test_a_quoted_trigger_key_keeps_every_approval_to_its_head(self) -> None:
        self._no_approval_carries_over('deploy:\n  "trigger":\n    include: ci/child.yml\n')

    def test_a_trigger_in_a_flow_mapping_keeps_every_approval_to_its_head(self) -> None:
        self._no_approval_carries_over("deploy: {trigger: {include: ci/child.yml}}\n")

    def test_a_child_pipeline_of_a_project_named_through_a_variable_keeps_every_approval_to_its_head(self) -> None:
        self._no_approval_carries_over(
            "deploy:\n  trigger:\n    include:\n      - project: $CI_PROJECT_PATH\n        ref: $CI_COMMIT_SHA\n"
            "        file: ci/child.yml\n"
        )

    def test_an_include_of_a_project_named_through_a_variable_keeps_every_approval_to_its_head(self) -> None:
        self._no_approval_carries_over(
            "include:\n  - project: $CI_PROJECT_PATH\n    ref: $CI_COMMIT_SHA\n    file: ci/child.yml\n"
        )

    def test_a_remote_include_named_through_a_variable_keeps_every_approval_to_its_head(self) -> None:
        self._no_approval_carries_over(
            "include:\n  - remote: 'https://$CI_SERVER_HOST/$CI_PROJECT_PATH/ci/child.yml'\n"
        )

    def test_a_default_branch_without_a_pipeline_file_is_unverified(self) -> None:
        self.forge.git("checkout", "-q", "master")
        self.forge.git("rm", "-q", CI_FILE)
        self.forge.git("commit", "-q", "-m", "drop the pipeline")
        self.forge.git("push", "-q", "origin", "master")
        self.forge.git("checkout", "-q", "-B", _CI_BRANCH, "master")
        self.forge.commit("src/b.py", "b = 2\n")

        assert self._push().ok

        assert self._skipped()
        [card] = self._cards()
        assert f"{CI_FILE} cannot be read on the default branch" in card.evidence["exhibit"]

    def test_an_approval_of_a_ci_definition_nobody_could_read_is_not_assumed_for_another_head(self) -> None:
        unreadable = CiFindings(unverified="the forge answered no CI path")
        with patch.object(ci_definition, "ci_findings", return_value=unreadable):
            assert self._push().ok
            [card] = self._cards()
            assert self._answer(card, ci_definition.APPROVE) == 1
            self.forge.commit("src/b.py", "b = 2\n")
            assert self._push().ok

        assert self._skipped()
        assert len(self._cards()) == 2
        assert self._hold()

    def test_fast_push_opens_the_merge_request_of_an_approved_ci_definition_change(self) -> None:
        self.forge.commit(CI_FILE, "stages: [deploy]\n", "fix: run the deploy stage")
        assert self._push().ok
        [card] = self._cards()
        assert self._answer(card, ci_definition.APPROVE) == 1
        record_ship_checks(self.ticket, self.forge.git("rev-parse", "HEAD"))
        client = Mock()
        client.open_pr.return_value = PrProbe.none()
        client.create_pr.return_value = "https://gitlab.com/example-group/example-product/-/merge_requests/7"
        outcome = FastPushOutcome(ok=True, branch=_CI_BRANCH, message="checkpoint")

        # `git remote get-url` answers the local bare repository `insteadOf` points at, not the configured address.
        with (
            patch("teatree.utils.git.remote_url", return_value=RULED_URL),
            patch("teatree.core.worktree.branch_owner.remote_url", return_value=RULED_URL),
        ):
            FastPusher(repo=self.forge.clone, forge=client)._upsert_pr(outcome, destination=RULED_URL)

        assert (outcome.pr_action, outcome.pr_skip_reason) == ("created", "")
        client.create_pr.assert_called_once()

    def test_a_card_about_older_content_is_withdrawn_when_the_branch_changes_the_file_again(self) -> None:
        self.forge.commit(CI_FILE, "stages: [deploy]\n")
        self._push()
        [older] = self._cards()
        self.forge.commit(CI_FILE, "stages: [deploy, extra]\n")

        assert self._push().ok

        older.refresh_from_db()
        assert not older.is_pending
        [current] = DeferredQuestion.pending().filter(dedupe_marker__startswith=ci_definition.CI_PREFIX)
        assert current.pk != older.pk
        assert self._answer(current, ci_definition.APPROVE) == 1
        assert self._hold() == ""

    def test_a_dismissed_card_is_asked_again_while_the_hold_stands(self) -> None:
        self.forge.commit(CI_FILE, "stages: [deploy]\n")
        self._push()
        DeferredQuestion.objects.filter(dedupe_marker__startswith=ci_definition.CI_PREFIX).update(
            dismissed_at=timezone.now()
        )

        ci_definition.chase(Ticket.objects.get(pk=self.ticket.pk))

        assert len(DeferredQuestion.pending().filter(dedupe_marker__startswith=ci_definition.CI_PREFIX)) == 1

    def test_a_branch_no_ticket_owns_is_refused_because_nobody_could_be_asked(self) -> None:
        Worktree.objects.all().delete()
        before = self.forge.remote_state()
        self.forge.commit(CI_FILE, "stages: [deploy]\n")

        refused = self._push()

        assert refused.failure is PushFailure.GATE_REFUSED
        assert "no ticket owns it" in refused.detail
        assert self.forge.remote_state() == before

    def test_the_git_guard_lets_the_push_the_seam_vetted_through_and_refuses_the_same_push_made_by_hand(self) -> None:
        self.forge.guard_shim(self.shim_directory)
        self.monkeypatch.setenv("PATH", f"{self.shim_directory}:{os.environ['PATH']}")
        self.forge.commit(CI_FILE, "stages: [deploy]\n")

        by_hand = self.forge.guarded("push", "origin", f"HEAD:refs/heads/{_CI_BRANCH}")
        pushed = self._push()

        assert by_hand.returncode != 0
        assert "goes through `t3 push`" in by_hand.stderr
        assert pushed.ok, pushed.detail
        assert self._skipped()

    def test_the_ship_runner_opens_no_merge_request_its_own_push_just_held(self) -> None:
        executor = ShipExecutor(self.ticket)
        host = Mock()
        spec = Mock(repo=str(self.forge.clone), branch=_CI_BRANCH)
        self.forge.commit(CI_FILE, "stages: [deploy]\n")
        assert self._push().ok

        opened = executor._open_pr_and_record(self.ticket, host, spec)

        assert not opened.ok
        assert "waits for" in opened.detail
        host.create_pr.assert_not_called()

    def test_fast_push_opens_no_merge_request_for_a_branch_that_changes_the_ci_definition(self) -> None:
        self.forge.commit(CI_FILE, "stages: [deploy]\n")
        client = Mock()
        client.open_pr.return_value = PrProbe.none()
        outcome = FastPushOutcome(ok=True, branch=_CI_BRANCH, message="checkpoint")

        FastPusher(repo=self.forge.clone, forge=client)._upsert_pr(outcome, destination=self.forge.url)

        assert outcome.pr_action == CI_DEFINITION_PR_SKIP
        assert CI_FILE in outcome.pr_skip_reason
        client.create_pr.assert_not_called()

    def test_a_gitleaks_finding_in_any_callers_commits_is_refused_before_anything_leaves(self) -> None:
        before = self.forge.remote_state()
        self.forge.commit("src/notes.txt", f"{scanner_finding()}\n")

        refused = self._push()

        assert refused.failure is PushFailure.GATE_REFUSED
        assert "src/notes.txt" in refused.detail
        assert self.forge.remote_state() == before


_SLOTS = Path("/run/factory-agent-run-sockets")
_COULD_NOT_RUN = "the repository's pre-push hooks could not run"


class TestChecksThatStopWithoutAnAnswer(TestCase):
    @pytest.fixture(autouse=True)
    def _build_slot(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.slot = Slot.build(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)

    def setUp(self) -> None:
        super().setUp()
        self.ticket = held(self.slot, 2130, Ticket.State.CODED)

    def _push(self, outcome: PushOutcome) -> tuple[dict[str, object], Mock]:
        request = push_job.Request(path=str(self.slot.path), branch=BRANCH, sha=self.slot.local_head)
        with patch.object(push_job, "push_branch", return_value=outcome) as pushed:
            [recorded] = push_job.push_now(self.ticket.pk, [request])["pushes"]
        return recorded, pushed

    def _aborted(self) -> PushOutcome:
        return PushOutcome(
            ok=False,
            branch=BRANCH,
            remote="origin",
            credential_source=CredentialSource.OVERLAY_ROUTE,
            detail="the repository's pre-push hooks ran past 2700s and were stopped",
            failure=PushFailure.GATE_ABORTED,
        )

    def _cards(self) -> list[DeferredQuestion]:
        return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=push_asks.GATES_PREFIX))

    def test_the_first_stop_is_tried_again_later_and_the_second_asks_the_admins_once(self) -> None:
        first, _ = self._push(self._aborted())
        assert first["landed"] is False
        assert self._cards() == []

        self._push(self._aborted())
        self._push(self._aborted())

        [card] = self._cards()
        options = CardOption.parse_all(card.options_json)
        assert [option.label for option in options] == [push_asks.CHECK_AGAIN, push_asks.PUSH_WITHOUT_CHECKS]
        assert [option.label for option in options if option.recommended] == [push_asks.CHECK_AGAIN]
        assert "ran past" in card.evidence["quoted"]
        assert self.slot.origin_head != self.slot.local_head

    def _stopped(self, reason: str) -> PushOutcome:
        return replace(self._aborted(), detail=f"{slot_hooks.ABORT_OPENING}{reason}); nothing was verified.")

    def _cards_after_stopping_on(self, reason: str) -> list[DeferredQuestion]:
        for _ in range(push_asks.ASK_AT_ABORT + 1):
            recorded, pushed = self._push(self._stopped(reason))
            assert recorded["landed"] is False
            assert recorded.get("seat_wait", False) is slot_hooks.waited_for_a_seat(self._stopped(reason).detail)
            assert pushed.call_args.kwargs["gates_waived"] is False
        return self._cards()

    def test_checks_that_waited_for_a_seat_are_tried_again_without_a_card(self) -> None:
        waited = f"{slot_hooks.SEAT_WAIT_REASON}: {SeatWaitError.under(_SLOTS, waited=120)}"

        assert slot_hooks.waited_for_a_seat(self._stopped(waited).detail)
        assert self._cards_after_stopping_on(waited) == []
        assert push_asks.ABORTS_KEY not in Ticket.objects.get(pk=self.ticket.pk).extra

    def test_checks_lost_with_their_pod_while_they_ran_still_count_and_ask(self) -> None:
        lost = SlotLostMidRunError.under(_SLOTS, because="the run's pod agent-run-7-0a1b2c3d was Evicted")

        assert len(self._cards_after_stopping_on(f"{_COULD_NOT_RUN}: {lost}")) == 1

    def test_checks_whose_job_was_refused_still_count_and_ask(self) -> None:
        refused = NoIdleSlotError.under(_SLOTS, because="the Kubernetes API answered 403 to POST jobs: exceeded quota")

        assert len(self._cards_after_stopping_on(f"{_COULD_NOT_RUN}: {refused}")) == 1

    def test_checks_whose_pod_never_listened_still_count_and_ask(self) -> None:
        silent = NoIdleSlotError.under(_SLOTS, waited=120, because="the run's pod is not listening: Pending")

        assert len(self._cards_after_stopping_on(f"{_COULD_NOT_RUN}: {silent}")) == 1

    def test_hook_output_that_quotes_the_seat_waits_words_still_counts_and_asks(self) -> None:
        quoted = f"prek in the slot ended with status 137: {slot_hooks.ABORT_OPENING}{slot_hooks.SEAT_WAIT_REASON}"

        assert len(self._cards_after_stopping_on(quoted)) == 1

    def _answer(self, card: DeferredQuestion, label: str) -> int:
        answered = card.apply_answer(label, resolved_via=DeferredQuestion.ResolvedVia.OPERATOR)
        DeferredQuestionAudit.objects.create(
            question=answered, action="answered", answer_text=label, resolver_id=_ADMIN
        )
        return apply_answered(question_ids=[card.pk])

    def test_a_ticket_parked_after_its_push_failures_has_its_work_pushed_once_an_admin_says_to(self) -> None:
        self._push(self._aborted())
        self._push(self._aborted())
        [card] = self._cards()
        Ticket.objects.get(pk=self.ticket.pk).merge_extra(
            merge_into_dicts={recovery.RECOVERY_KEY: {"push": {"parked": True, "retries": 3, "debugging": 3}}}
        )

        assert self._answer(card, push_asks.PUSH_WITHOUT_CHECKS) == 1
        run_worker()

        assert self.slot.origin_head == self.slot.local_head
        assert not recovery.states(Ticket.objects.get(pk=self.ticket.pk)).get("push", {}).get("parked")

    def test_an_admin_who_says_to_push_without_the_checks_has_that_exact_head_pushed_without_them(self) -> None:
        self._push(self._aborted())
        self._push(self._aborted())
        [card] = self._cards()

        assert self._answer(card, push_asks.PUSH_WITHOUT_CHECKS) == 1
        landed = PushOutcome(
            ok=True,
            branch=BRANCH,
            remote="origin",
            credential_source=CredentialSource.OVERLAY_ROUTE,
            pushed_sha=self.slot.local_head,
        )
        recorded, pushed = self._push(landed)

        assert recorded["landed"] is True
        assert pushed.call_args.kwargs["gates_waived"] is True
        assert "push_gate_aborts" not in Ticket.objects.get(pk=self.ticket.pk).extra

    def test_leaving_an_aborted_push_to_the_factory_queues_a_checked_retry(self) -> None:
        self._push(self._aborted())
        self._push(self._aborted())
        [card] = self._cards()
        Ticket.objects.get(pk=self.ticket.pk).merge_extra(
            merge_into_dicts={
                recovery.RECOVERY_KEY: {"push": {"parked": True, "retries": 3, "debugging": 3}},
                push_asks.WAIVED_KEY: {BRANCH: self.slot.local_head},
            }
        )
        assert self._answer(card, "You pick") == 1
        self.ticket.refresh_from_db()
        assert BRANCH not in self.ticket.extra.get(push_asks.WAIVED_KEY, {})
        assert len(push_jobs()) == 1
        with patch.object(push_job, "push_branch", return_value=self._aborted()) as retried:
            run_worker()

        retried.assert_called_once()
        assert retried.call_args.kwargs["gates_waived"] is False
        assert not recovery.states(Ticket.objects.get(pk=self.ticket.pk)).get("push", {}).get("parked")

    def _bind_slack_reply(self, card: DeferredQuestion, text: str, backend: Mock) -> BoundAnswer | None:
        card.slack_channel = "D1"
        card.slack_ts = "1.0"
        card.save(update_fields=["slack_channel", "slack_ts"])
        reply = PendingChatInjection(channel="D1", thread_ts="1.0", slack_ts="2.0", user_id=backend.user_id, text=text)
        with patch.object(option_reading, "_model_choice", return_value=2):
            bound = bind_reply(reply, reader=instruction_reader, backend=backend)
        return bound if isinstance(bound, BoundAnswer) else None

    @pytest.mark.usefixtures("on_the_built_in_overlay")
    def test_slack_delegation_runs_the_workers_checks(self) -> None:
        self._push(self._aborted())
        self._push(self._aborted())
        [card] = self._cards()
        backend = Mock(user_id="U1", **{"open_dm.return_value": "D1"})

        bound = self._bind_slack_reply(card, "Up to you.", backend)
        assert bound is not None
        assert apply_bound_answer(bound, backend=backend)
        with patch.object(push_job, "push_branch", return_value=self._aborted()) as retried:
            run_worker()

        retried.assert_called_once()
        assert retried.call_args.kwargs["gates_waived"] is False

    @pytest.mark.usefixtures("on_the_built_in_overlay")
    def test_slack_requires_direct_selection_to_waive_the_checks(self) -> None:
        self._push(self._aborted())
        self._push(self._aborted())
        [card] = self._cards()
        backend = Mock(user_id="U1", **{"open_dm.return_value": "D1"})
        assert self._bind_slack_reply(card, "Please do whatever works best for this branch.", backend) is None

        bound = self._bind_slack_reply(card, "2", backend)
        assert bound is not None
        assert apply_bound_answer(bound, backend=backend)
        with patch.object(push_job, "push_branch", return_value=self._aborted()) as retried:
            run_worker()

        retried.assert_called_once()
        assert retried.call_args.kwargs["gates_waived"] is True

    def test_a_stored_slack_label_without_direct_selection_cannot_waive_the_checks(self) -> None:
        self._push(self._aborted())
        self._push(self._aborted())
        [card] = self._cards()
        assert apply_bound_answer(BoundAnswer(card, push_asks.PUSH_WITHOUT_CHECKS, typed_in=TypedIn.CHAT))

        assert push_jobs() == []
        self.ticket.refresh_from_db()
        assert not push_asks.gates_waived(self.ticket, branch=BRANCH, sha=self.slot.local_head)

    def test_a_preexisting_waiver_without_direct_selection_cannot_skip_the_workers_checks(self) -> None:
        self._push(self._aborted())
        self._push(self._aborted())
        [card] = self._cards()
        assert apply_bound_answer(BoundAnswer(card, push_asks.PUSH_WITHOUT_CHECKS, typed_in=TypedIn.CHAT))
        Ticket.objects.get(pk=self.ticket.pk).merge_extra(
            merge_into_dicts={push_asks.WAIVED_KEY: {BRANCH: self.slot.local_head}}
        )

        _, pushed = self._push(self._aborted())

        assert pushed.call_args.kwargs["gates_waived"] is False


@pytest.fixture
def forge(tmp_path: Path) -> Forge:
    return build_forge(tmp_path)


def test_a_force_push_to_the_default_branch_is_still_refused_and_a_factory_branch_still_lands(forge: Forge) -> None:
    forge.checkout_new("work")
    forge.commit("src/b.py", "b = 2\n")
    before = forge.remote_state()

    forced = forge.guarded("push", "--force", "origin", "HEAD:refs/heads/master")
    assert forced.returncode != 0
    assert forge.remote_state() == before

    plain = forge.guarded("push", "origin", "HEAD:refs/heads/factory/7-fix-x")
    assert plain.returncode == 0, plain.stderr
    assert forge.remote_state() != before


@cache
def _sources() -> dict[str, str]:
    return {str(path.relative_to(_SRC)): path.read_text() for path in _SRC.rglob("*.py")}


def _tree(name: str) -> ast.Module:
    return parsed_file(_SRC / name)


def _trees_mentioning(*needles: str) -> dict[str, ast.Module]:
    """Only a file whose text holds a needle can name it, so the rest are never parsed."""
    return {name: _tree(name) for name, text in _sources().items() if any(needle in text for needle in needles)}


def _calls(tree: ast.AST) -> set[str]:
    return {
        node.func.attr if isinstance(node.func, ast.Attribute) else getattr(node.func, "id", "")
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
    }


def _names(tree: ast.AST) -> set[str]:
    named: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Name):
            named.add(node.id)
        elif isinstance(node, ast.Attribute):
            named.add(node.attr)
        elif isinstance(node, ast.ImportFrom):
            named.update(alias.name for alias in node.names)
    return named


def _refusing_functions(tree: ast.AST) -> set[str]:
    return {
        function.name
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef)
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
        and getattr(node.func, "id", "") == "_recorded"
        and any(keyword.arg == "detail" for keyword in node.keywords)
    }


def _functions_naming(tree: ast.AST, name: str) -> set[str]:
    return {
        function.name
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef) and name in _names(function)
    }


def _lines_of_calls(function: ast.FunctionDef) -> dict[str, int]:
    return {
        getattr(node.func, "id", getattr(node.func, "attr", "")): node.lineno
        for node in ast.walk(function)
        if isinstance(node, ast.Call)
    }


def _lines_of_names(function: ast.FunctionDef) -> dict[str, int]:
    return {
        node.id if isinstance(node, ast.Name) else node.attr: node.lineno
        for node in ast.walk(function)
        if isinstance(node, ast.Name | ast.Attribute)
    }


_MERGE_REQUEST_OPENERS = {
    ("core/management/commands/_ensure_pr.py", "create_verified_pr"): "opening_wait",
    ("core/runners/ship.py", "_open_pr_and_record"): "pr_open_hold",
    ("core/push/fast_push.py", "_upsert_pr"): "new_merge_request",
}


def _creators_of_merge_requests(trees: dict[str, ast.AST]) -> dict[tuple[str, str], dict[str, int]]:
    return {
        (name, function.name): _lines_of_names(function)
        for name, tree in trees.items()
        if not name.startswith("backends/")
        for function in ast.walk(tree)
        # A forge's own ``create_pr`` is an adapter: whoever calls it is the opener counted here.
        if isinstance(function, ast.FunctionDef) and function.name != "create_pr" and "create_pr" in _calls(function)
    }


def _callers_tree_wide(name: str) -> set[tuple[str, str]]:
    return {
        (module, function.name)
        for module, tree in _trees_mentioning(name).items()
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef) and name in _calls(function)
    }


def test_no_second_path_refuses_or_defers_the_push_of_a_ticket_branch() -> None:
    review_milestones = {"has_passed_review", "POST_REVIEW_STATES", "_PUSHED_STATES", "publication_hold"}
    deciders = {
        name for name, tree in _trees_mentioning(*review_milestones).items() if review_milestones & _names(tree)
    }
    [push_function] = [
        node
        for node in ast.walk(_tree("core/forge_push.py"))
        if isinstance(node, ast.FunctionDef) and node.name == "push_branch"
    ]
    looks = _lines_of_calls(push_function)
    seam = _tree("started_tickets/push_seam.py")
    core_seam = _tree("core/forge_push_verdict.py")

    assert looks["_judged"] < looks["_sent"]
    assert _functions_naming(_tree("core/forge_push.py"), "push_judged") == {"_sent"}
    assert _functions_naming(_tree("core/forge_push.py"), "hooks_verdict") == {"_judged"}
    assert _functions_naming(core_seam, "looked_at") == {"hooks_verdict"}
    assert _functions_naming(seam, "findings_of") == {"_ci_definition_verdict", "push_landed", "ci_definition_pending"}
    assert _functions_naming(seam, "approved") == {"_ci_definition_verdict", "ci_definition_pending"}
    approvers = {name for name, tree in _trees_mentioning("approved(").items() if "ci_definition" in _names(tree)}
    assert {name for name in approvers if "approved" in _calls(_tree(name))} <= {
        "started_tickets/push_seam.py",
        "started_tickets/ci_definition.py",
    }
    assert {name for name, tree in _trees_mentioning("digest_of").items() if "digest_of" in _names(tree)} == {
        "started_tickets/ci_definition.py"
    }
    assert _callers_tree_wide("include_closure") == {("forge_writer/rules/pipeline_files.py", "definition_files")}
    assert _callers_tree_wide("definition_files") == {
        ("forge_writer/rules/pipeline_files.py", "default_branch_files"),
        ("forge_writer/rules/pipeline_files.py", "definition_digest"),
    }
    assert _callers_tree_wide("default_branch_files") == {
        ("forge_writer/rules/push.py", "_ci_definition_unverified"),
        ("forge_writer/probe/writer_rules.py", "read_repository"),
    }
    ci_names = {"definition_files", "include_closure", "ci_files", "CiFindings"}
    ci_hashers = {
        (module, function.name)
        for module, tree in _trees_mentioning("sha256").items()
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef) and "sha256" in _calls(function) and ci_names & _names(function)
    }
    assert ci_hashers == {
        ("forge_writer/rules/pipeline_files.py", "definition_digest"),
        ("started_tickets/ci_definition.py", "digest_of"),
    }
    digest_homes = {
        (module, function.name)
        for module, tree in _trees_mentioning("sha256").items()
        if module.startswith("forge_writer/rules/") or module == "started_tickets/ci_definition.py"
        for function in ast.walk(tree)
        if isinstance(function, ast.FunctionDef) and "sha256" in _calls(function)
    }
    assert digest_homes == {
        ("forge_writer/rules/pipeline_files.py", "definition_digest"),
        ("started_tickets/ci_definition.py", "digest_of"),
        ("started_tickets/ci_definition.py", "marker_of"),
    }
    assert _functions_naming(seam, "mint") == {"_proved"}
    assert not {name for name in deciders if name.startswith("example/") or name == "agents/interrupted_work.py"}
    assert _refusing_functions(_tree("started_tickets/push_job.py")) == {
        "_push",
        "_push_unpushed",
        "_pushed",
        "_replaced",
        "_settled",
        "_settled_or_merged",
        "_under_reservation",
    }
    assert not {
        name for name in _functions_naming(_tree("forge_writer/rules/push.py"), "ci_files") if name.endswith("refusal")
    }
    assert _functions_naming(_tree("agent_sandbox/push_gates.py"), "HooksNeverRanError") == {
        "_verdict_of",
        "gate_hooks_verdict",
    }
    assert _functions_naming(_tree("agent_sandbox/slot_hooks.py"), "HooksNeverRanError") == {"ran"}
    holders = {
        name for name, tree in _trees_mentioning("PR_OPEN_HOLD_KEY").items() if "PR_OPEN_HOLD_KEY" in _names(tree)
    }
    assert holders == {"core/models/ticket_status.py", "started_tickets/ci_definition.py"}
    parsers = {
        name
        for name, tree in _trees_mentioning("added_lines_from_diff").items()
        if any(isinstance(node, ast.FunctionDef) and node.name == "added_lines_from_diff" for node in ast.walk(tree))
    }
    assert parsers <= {"core/push/push_range.py"}


def test_every_merge_request_is_opened_after_its_hold_was_read_and_no_variable_stands_in_for_a_proof() -> None:
    trees = {name: _tree(name) for name in _sources()}

    openers = _creators_of_merge_requests(trees)

    assert set(openers) == set(_MERGE_REQUEST_OPENERS)
    for key, reader in _MERGE_REQUEST_OPENERS.items():
        assert openers[key][reader] < openers[key]["create_pr"], key
    assert _functions_naming(trees["core/runners/ship.py"], "pr_open_hold") == {
        "_refusal_before_outward_write",
        "_open_pr_and_record",
    }
    [withheld] = [
        function
        for function in ast.walk(trees["core/push/new_merge_request.py"])
        if isinstance(function, ast.FunctionDef) and function.name == "_withheld"
    ]
    assert "ci_definition_pending" in _lines_of_calls(withheld)
    assert "opening_wait" in _names(withheld)
    assert not {name for name, tree in trees.items() if "PUSH_FLOW_ENV" in _names(tree)}
    guard = trees["agent_sandbox/git_guard.py"]
    assert {"claim"} <= _calls(guard)
