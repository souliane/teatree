"""Both review entry points accept an independent review when a per-PR skill is configured."""

from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command

from teatree.agents._runner_options import _resolve_task_cwd
from teatree.agents.dispatch_preflight import review_diff_brief_lines
from teatree.agents.open_mr_checkout import open_mr_checkout_refusal
from teatree.agents.phase_blocks import _green_proof_binding_lines
from teatree.agents.returned_envelope_recorder import record_returned_envelopes
from teatree.agents.review_context_recorder import record_returned_review_context
from teatree.agents.review_envelope_recorder import record_returned_review_envelope
from teatree.agents.runner_skill_staging import staged_skills_or_refusal
from teatree.config import get_effective_settings
from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.models import ConfigSetting, PullRequest, Session, Task, Ticket, Worktree
from teatree.core.models.errors import ReviewCompletionRefusedError
from teatree.core.models.review_checkout import gate_review_reason, queued_repo
from teatree.core.models.review_target import review_completion_refusal, review_target_for_task
from teatree.core.models.shippable_work import shipping_checkout, worktree_bearings
from teatree.core.models.task_checkout import checkout_path_for
from teatree.core.models.task_phase_disposition import advance_self_reviewed_ticket
from teatree.core.models.ticket_checkouts import CheckoutHeadReader
from teatree.core.models.ticket_evidence import recorded_anti_vacuity_attestation
from teatree.core.review.review_skill_diff import ReviewSkillDiff
from teatree.core.runners.ship import resolve_ship_worktree
from teatree.utils.git import head_sha
from tests._git_repo import make_git_repo, run_git
from tests.factories import record_test_plan
from tests.teatree_core._self_review_helpers import completed_self_review, self_review_result
from tests.teatree_core.conftest import (
    linked_test_checkout,
    record_maker_review_for_test,
    record_review_context_for_test,
)
from tests.teatree_core.models._shared import _init_repo_with_branch


@pytest.fixture
def _unset_review_skill_by_default(db: None) -> None:
    ConfigSetting.objects.set_value("review_skill", "t3:review", scope="t3-teatree")


@pytest.mark.django_db
class TestConfiguredReviewerCompletion:
    @pytest.mark.parametrize("manual", [True, False], ids=["phase-visit", "returned-verdict"])
    def test_a_configured_review_skill_needs_only_the_review_itself(self, tmp_path: Path, *, manual: bool) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.TESTED)
        assert get_effective_settings(ticket.overlay).review_skill == "t3:review"
        checkout = linked_test_checkout(ticket, tmp_path)
        sha = head_sha(str(checkout))
        record_maker_review_for_test(ticket, sha)
        record_review_context_for_test(ticket)
        session = Session.objects.create(ticket=ticket, agent_id="cold-reviewer")
        if manual:
            Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.COMPLETED)
            call_command("lifecycle", "visit-phase", str(ticket.pk), "reviewing", agent_id=session.agent_id)
        else:
            task = Task.objects.create(ticket=ticket, session=session, phase="reviewing")
            task.claim(claimed_by=session.agent_id)
            result = self_review_result("merge_safe", reviewed_sha=sha)
            assert record_returned_review_envelope(task, result, phase="reviewing") == ""
            task.complete_with_attempt(result=result)
            task.refresh_from_db()
            assert task.status == Task.Status.COMPLETED
        session.refresh_from_db()
        ticket.refresh_from_db()
        assert "reviewing" in session.visited_phases
        assert ticket.state == Ticket.State.SELF_REVIEWED

    @pytest.mark.parametrize("route", ["record", "complete"])
    def test_an_unrelated_head_does_not_count_as_the_review_of_an_unpublished_checkout(
        self, tmp_path: Path, route: str
    ) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.TESTED)
        checkout = linked_test_checkout(ticket, tmp_path)
        sha = head_sha(str(checkout))
        record_maker_review_for_test(ticket, sha)
        record_review_context_for_test(ticket)
        session = Session.objects.create(ticket=ticket, agent_id="cold-reviewer")
        task = Task.objects.create(ticket=ticket, session=session, phase="reviewing")
        task.claim(claimed_by=session.agent_id)
        result = self_review_result("merge_safe", reviewed_sha="e" * 40)
        if route == "record":
            assert sha in record_returned_review_envelope(task, result, phase="reviewing")
        else:
            with pytest.raises(ReviewCompletionRefusedError, match=sha):
                task.complete_with_attempt(result=result)
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED

    @pytest.mark.parametrize(
        ("source", "step"),
        [
            ("tracker", "legacy"),
            ("tracker", "preflight"),
            ("tracker", "stack"),
            ("tracker", "dispatch"),
            ("tracker", "evidence"),
            ("tracker", "record"),
            ("second", "record"),
        ],
    )
    def test_the_unpublished_review_names_the_checkout_that_will_ship(
        self, tmp_path: Path, source: str, step: str
    ) -> None:
        repos = ["sample/first", "sample/second"]
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            state=Ticket.State.TESTED,
            issue_url=f"https://github.com/sample/{source}/issues/42",
            repos=repos,
        )
        heads = {}
        for index, repo in enumerate(repos):
            checkout = tmp_path / repo
            commits = index if source == "tracker" else index + 1
            _init_repo_with_branch(checkout, branch="feature", commits_ahead=commits)
            Worktree.objects.create(
                ticket=ticket, repo_path=repo, branch="feature", extra={"worktree_path": str(checkout)}
            )
            heads[repo] = head_sha(str(checkout))
        current = heads[repos[1 if source == "tracker" else 0]]
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        result = self_review_result("merge_safe", reviewed_sha=current, reviewed_heads=heads)
        result["integration_review"] = {"repos": repos}
        if step == "legacy":
            ticket.worktrees.filter(repo_path=repos[1]).update(repo_path=str(tmp_path / repos[1]), extra={})
            assert ticket.has_shippable_diff()
            checkout = shipping_checkout(ticket)
            assert checkout is not None
            assert CheckoutHeadReader.read(checkout)[0] == current
            assert resolve_ship_worktree(ticket, worktree_bearings(checkout)) == checkout
        elif step == "preflight":
            run_git(tmp_path / repos[1], "switch", "-c", "wrong", "HEAD~1")
            assert checkout_path_for(ticket, task.pk) == str(tmp_path / repos[1])
        elif step == "stack":
            with (
                patch("teatree.agents.runner_skill_staging.stage_skills_for_dispatch", return_value=[]),
                patch("teatree.agents.runner_skill_staging.resolve_skill_bundle", return_value=[]) as resolve,
            ):
                staged_skills_or_refusal(task, phase="reviewing", overlay_skill_metadata={})
            assert resolve.call_args.kwargs["detection_root"] == tmp_path / repos[1]
        elif step == "dispatch":
            assert _resolve_task_cwd(task) == str(tmp_path / repos[1])
        elif step == "evidence":
            with patch.object(Ticket, "record_anti_vacuity_attestation") as record:
                assert record_returned_review_context(task, result, phase="reviewing") == ""
            assert record.call_args.args[0] == current
        else:
            assert record_returned_review_envelope(task, result, phase="reviewing") == ""

    def test_a_hold_on_the_current_head_can_return_to_rework_without_renewing_old_proof(self, tmp_path: Path) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.TESTED)
        checkout = linked_test_checkout(ticket, tmp_path)
        original = head_sha(str(checkout))
        record_maker_review_for_test(ticket, original)
        run_git(checkout, "commit", "--allow-empty", "-m", "advance the review head")
        task = completed_self_review(ticket, "hold", reviewed_sha=head_sha(str(checkout)))
        assert review_completion_refusal(task) == ""
        task.attempts.update(result=self_review_result("hold", reviewed_sha=original))
        assert review_completion_refusal(task)

    @pytest.mark.parametrize("step", ["visit", "replay"])
    def test_a_stale_attestation_cannot_credit_a_parent_or_a_new_checkout(self, tmp_path: Path, step: str) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.TESTED)
        checkout = linked_test_checkout(ticket, tmp_path)
        head = head_sha(str(checkout))
        record_maker_review_for_test(ticket, head)
        record_review_context_for_test(ticket)
        if step == "visit":
            removed = checkout / "removed"
            removed.mkdir()
            ticket.worktrees.update(extra={"worktree_path": str(removed)})
            session = Session.objects.create(ticket=ticket, agent_id="cold-reviewer")
            Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.COMPLETED)
            with pytest.raises(SystemExit):
                call_command("lifecycle", "visit-phase", str(ticket.pk), "reviewing", agent_id=session.agent_id)
            session.refresh_from_db()
            assert "reviewing" not in session.visited_phases
        else:
            run_git(checkout, "commit", "--allow-empty", "-m", "advance the review head")
            task = completed_self_review(ticket, "merge_safe", reviewed_sha=head_sha(str(checkout)))
            with ticket.read_git_before_completing("reviewing", strict=True):
                assert not advance_self_reviewed_ticket(task, ticket)
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED

    def _second_repository_review(self, tmp_path: Path) -> tuple[Task, dict[str, str]]:
        repos = ["sample/first", "sample/second"]
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            state=Ticket.State.SELF_REVIEWED,
            issue_url="https://github.com/sample/tracker/issues/42",
            repos=repos,
        )
        record_test_plan(ticket)
        heads = {}
        for index, repo in enumerate(repos):
            checkout = tmp_path / repo
            _init_repo_with_branch(checkout, branch="feature", commits_ahead=index + 1)
            run_git(checkout, "remote", "add", "origin", f"https://github.com/{repo}.git")
            run_git(checkout, "update-ref", "refs/remotes/origin/main", "main")
            Worktree.objects.create(
                ticket=ticket, repo_path=repo, branch="feature", extra={"worktree_path": str(checkout)}
            )
            heads[repo] = head_sha(str(checkout))
        head = heads[repos[1]]
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket),
            phase="reviewing",
            execution_reason=gate_review_reason(head, repos[1]),
        )
        return task, heads

    @pytest.mark.parametrize("step", ["sibling", "siblings", "align", "published", "binding", "diff"])
    def test_review_dispatch_uses_only_the_queued_repository(self, tmp_path: Path, step: str) -> None:
        task, heads = self._second_repository_review(tmp_path)
        ticket = task.ticket
        repos = list(heads)
        head = heads[repos[1]]
        if step == "diff":
            assert "f1.txt" in "\n".join(review_diff_brief_lines(task))
            return
        extra = {"siblings": ["third"], "published": ["second"], "binding": ["second"]}
        for name in ["first", *extra.get(step, [])]:
            PullRequest.objects.create(
                ticket=ticket,
                overlay="t3-teatree",
                url=f"https://github.com/sample/{name}/pull/42",
                repo=f"sample/{name}",
                iid="42",
                state=PullRequest.State.OPEN,
            )
        if step == "align":
            with patch("teatree.agents.open_mr_checkout._align", return_value="wrong PR") as align:
                assert open_mr_checkout_refusal(task, phase="reviewing") is None
                align.assert_not_called()
            return
        if step == "published":
            assert checkout_path_for(ticket, task.pk) == str(tmp_path / repos[1])
            with patch("teatree.agents.open_mr_checkout._align", return_value=None) as align:
                assert open_mr_checkout_refusal(task, phase="reviewing") is None
                assert align.call_args.args[1].path == str(tmp_path / repos[1])
            return
        if step == "binding":
            with patch("teatree.core.review.live_head.live_head_at", return_value=LiveHeadRead.of(head)):
                brief = "\n".join(_green_proof_binding_lines(task))
            assert f"t3 review checkout https://github.com/sample/second/pull/42 --sha {head}" in brief
            return
        assert review_target_for_task(task) is None
        assert ReviewSkillDiff.read(ticket, task).head_sha == head
        assert checkout_path_for(ticket, task.pk) == str(tmp_path / repos[1])

    @pytest.mark.parametrize("step", ["preflight", "skill", "verdict", "proof", "conflict", "conflicting_proof"])
    def test_a_review_queued_for_the_second_repo_judges_that_repo(self, tmp_path: Path, step: str) -> None:
        task, heads = self._second_repository_review(tmp_path)
        ticket = task.ticket
        repos = list(heads)
        head = heads[repos[1]]
        if step in {"conflict", "conflicting_proof"}:
            heads[repos[1]] = "e" * 40
        result = self_review_result("merge_safe", reviewed_sha=head, reviewed_heads=heads)
        result["integration_review"] = {"repos": repos}
        if step == "conflict":
            assert record_returned_review_envelope(task, result, phase="reviewing")
        elif step == "conflicting_proof":
            assert record_returned_review_context(task, result, phase="reviewing")
            ticket.refresh_from_db()
            assert not recorded_anti_vacuity_attestation(ticket, head)
        elif step == "preflight":
            assert checkout_path_for(ticket, task.pk) == str(tmp_path / repos[1])
        elif step == "skill":
            assert ReviewSkillDiff.read(ticket, task).head_sha == head
        elif step == "proof":
            assert record_returned_review_context(task, result, phase="reviewing") == ""
            ticket.refresh_from_db()
            assert recorded_anti_vacuity_attestation(ticket, head)
        else:
            assert record_returned_review_envelope(task, result, phase="reviewing") == ""

    @pytest.mark.parametrize("source", ["forge", "local"])
    def test_a_manual_review_of_a_live_pr_checks_the_published_head(self, tmp_path: Path, source: str) -> None:
        ticket = Ticket.objects.create(
            overlay="t3-teatree", state=Ticket.State.TESTED, issue_url="https://github.com/sample/repo/issues/42"
        )
        checkout = linked_test_checkout(ticket, tmp_path)
        PullRequest.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            url="https://github.com/sample/repo/pull/42",
            repo="sample/repo",
            iid="42",
            state=PullRequest.State.OPEN,
        )
        head = "e" * 40
        record_maker_review_for_test(ticket, head if source == "forge" else head_sha(str(checkout)))
        record_review_context_for_test(ticket)
        session = Session.objects.create(ticket=ticket, agent_id="cold-reviewer")
        Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.COMPLETED)
        with patch("teatree.core.review.live_head.live_head_at", return_value=LiveHeadRead.of(head)):
            if source == "local":
                with pytest.raises(SystemExit):
                    call_command("lifecycle", "visit-phase", str(ticket.pk), "reviewing", agent_id=session.agent_id)
            else:
                call_command("lifecycle", "visit-phase", str(ticket.pk), "reviewing", agent_id=session.agent_id)
        session.refresh_from_db()
        assert ("reviewing" in session.visited_phases) == (source == "forge")

    def test_a_manual_review_cannot_reuse_proof_for_a_previous_commit(self, tmp_path: Path) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.TESTED)
        checkout = linked_test_checkout(ticket, tmp_path)
        record_maker_review_for_test(ticket, head_sha(str(checkout)))
        record_review_context_for_test(ticket)
        session = Session.objects.create(ticket=ticket, agent_id="cold-reviewer")
        Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.COMPLETED)
        run_git(checkout, "commit", "--allow-empty", "-m", "advance the review head")
        with pytest.raises(SystemExit):
            call_command("lifecycle", "visit-phase", str(ticket.pk), "reviewing", agent_id=session.agent_id)
        session.refresh_from_db()
        ticket.refresh_from_db()
        assert "reviewing" not in session.visited_phases
        assert ticket.state == Ticket.State.TESTED

    def test_an_author_review_of_a_live_pr_leaves_proof_binding_to_the_verdict(self, tmp_path: Path) -> None:
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            state=Ticket.State.TESTED,
            issue_url="https://github.com/sample/repo/pull/42",
            extra={"reviewed_sha": "e" * 40},
        )
        checkout = linked_test_checkout(ticket, tmp_path)
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        result = self_review_result("merge_safe", reviewed_sha="e" * 40)
        assert record_returned_review_context(task, result, phase="reviewing") == ""
        ticket.refresh_from_db()
        assert not recorded_anti_vacuity_attestation(ticket, head_sha(str(checkout)))
        target = review_target_for_task(task)
        assert target is not None
        assert record_returned_review_envelope(task, result, phase="reviewing", target=target) == ""
        ticket.refresh_from_db()
        assert recorded_anti_vacuity_attestation(ticket, "e" * 40)

    def test_a_stale_review_cannot_write_proof_for_the_current_commit(self, tmp_path: Path) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.TESTED)
        checkout = linked_test_checkout(ticket, tmp_path)
        head = head_sha(str(checkout))
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        result = self_review_result("merge_safe", reviewed_sha="e" * 40)
        assert record_returned_envelopes(task, result, phase="reviewing", envelope_parsed=True)
        ticket.refresh_from_db()
        assert not recorded_anti_vacuity_attestation(ticket, head)

    @pytest.mark.parametrize("source", ["sole", "legacy", "bare", "bare-retry", "bare-url", "hold", "unverified"])
    def test_the_repository_under_review_is_stable_across_retries_and_published_requests(
        self, tmp_path: Path, source: str
    ) -> None:
        task, heads = self._second_repository_review(tmp_path)
        ticket = task.ticket
        repo = "sample/second"
        path = str(tmp_path / repo)
        if source in {"hold", "unverified"}:
            result = self_review_result(source, reviewed_sha=heads[repo])
            task.status = Task.Status.COMPLETED
            task.save(update_fields=["status"])
            task.attempts.create(result=result, exit_code=0)
            assert not advance_self_reviewed_ticket(task, ticket)
            followup = ticket.tasks.exclude(pk=task.pk).get()
            if source == "unverified":
                assert queued_repo(followup) == repo
            else:
                assert followup.phase == "coding"
            assert checkout_path_for(ticket, followup.pk) == path
            return
        url = f"https://github.com/{repo}/pull/42"
        if source == "bare-url":
            ticket.issue_url = url
            ticket.save(update_fields=["issue_url"])
        else:
            PullRequest.objects.create(
                ticket=ticket,
                overlay="t3-teatree",
                url=url,
                repo=repo,
                iid="42",
                state=PullRequest.State.OPEN,
            )
        if source.startswith("bare"):
            ticket.repos = ["first", "second"]
            ticket.save(update_fields=["repos"])
            ticket.worktrees.filter(repo_path=repo).update(repo_path="second")
            task.execution_reason = gate_review_reason(heads[repo], "second") if source == "bare" else ""
        elif source == "legacy":
            ticket.worktrees.filter(repo_path=repo).update(repo_path=path, extra={})
            task.execution_reason = gate_review_reason(heads[repo], path)
        else:
            task.execution_reason = ""
        task.save(update_fields=["execution_reason"])
        target = review_target_for_task(task)
        assert target is not None
        assert target.slug == repo
        assert checkout_path_for(ticket, task.pk) == path
        assert "f1.txt" in "\n".join(review_diff_brief_lines(task))
        if source != "bare-url":
            with patch("teatree.agents.open_mr_checkout._align", return_value=None) as align:
                assert open_mr_checkout_refusal(task, phase="reviewing") is None
                assert align.call_args.args[1].path == path

    @pytest.mark.parametrize("source", ["held", "retry", "case"])
    def test_an_author_review_stays_with_its_repository(self, tmp_path: Path, source: str) -> None:
        task, heads = self._second_repository_review(tmp_path)
        ticket = task.ticket
        repo = "sample/second"
        if source == "held":
            run_git(tmp_path / "sample/first", "reset", "--hard", "main")
        else:
            PullRequest.objects.create(
                ticket=ticket,
                overlay=ticket.overlay,
                url=f"https://github.com/{repo.title() if source == 'case' else repo}/pull/42",
                repo=repo,
                iid="42",
                state=PullRequest.State.OPEN,
            )
        if source == "case":
            assert review_target_for_task(task) is not None
            return
        task.execution_reason = ""
        task.status = Task.Status.COMPLETED
        task.save(update_fields=["execution_reason", "status"])
        assert checkout_path_for(ticket, task.pk) == str(tmp_path / repo)
        result = self_review_result("hold" if source == "held" else "unverified", reviewed_sha=heads[repo])
        task.attempts.create(result=result, exit_code=0)
        assert not advance_self_reviewed_ticket(task, ticket)
        followup = ticket.tasks.exclude(pk=task.pk).get()
        assert checkout_path_for(ticket, followup.pk) == str(tmp_path / repo)

    @pytest.mark.parametrize("route", ["evidence", "skill", "ship"])
    def test_an_absolute_legacy_checkout_binds_the_whole_review(self, tmp_path: Path, route: str) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.TESTED)
        checkout = tmp_path / "project"
        _init_repo_with_branch(checkout, branch="feature", commits_ahead=1)
        run_git(checkout, "remote", "add", "origin", "https://github.com/sample/project.git")
        run_git(checkout, "update-ref", "refs/remotes/origin/main", "main")
        Worktree.objects.create(ticket=ticket, repo_path=str(checkout), branch="feature")
        head = head_sha(str(checkout))
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        if route == "ship":
            carrier = shipping_checkout(ticket)
            assert carrier is not None
            assert CheckoutHeadReader.read(carrier)[0] == head
            assert worktree_bearings(carrier)["ship_invoking_path"] == str(checkout)
        elif route == "skill":
            assert ReviewSkillDiff.read(ticket, task).head_sha == head
        else:
            result = self_review_result("merge_safe", reviewed_sha=head)
            assert record_returned_review_context(task, result, phase="reviewing") == ""
            ticket.refresh_from_db()
            assert recorded_anti_vacuity_attestation(ticket, head)

    def test_a_directory_left_under_another_checkout_cannot_credit_its_parent(self, tmp_path: Path) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.TESTED)
        parent = make_git_repo(tmp_path / "source")
        checkout = parent / "removed"
        checkout.mkdir()
        Worktree.objects.create(
            ticket=ticket, repo_path="sample/project", branch="feature", extra={"worktree_path": str(checkout)}
        )
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        result = self_review_result("merge_safe", reviewed_sha=head_sha(str(parent)))
        assert record_returned_review_envelope(task, result, phase="reviewing")

    @pytest.mark.parametrize("reason", ["missing", "sibling", "stale"])
    def test_an_unpublished_review_cannot_credit_an_unrelated_tree(self, tmp_path: Path, reason: str) -> None:
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            state=Ticket.State.TESTED,
            issue_url="https://github.com/sample/project/issues/42",
            repos=["sample/project"],
        )
        checkout = linked_test_checkout(ticket, tmp_path)
        head = head_sha(str(checkout))
        if reason == "stale":
            task = completed_self_review(ticket, "merge_safe", reviewed_sha=head)
            run_git(checkout, "commit", "--allow-empty", "-m", "changed after review")
            current = head_sha(str(checkout))
            record_maker_review_for_test(ticket, current)
            record_review_context_for_test(ticket)
            with ticket.read_git_before_completing("reviewing", strict=True):
                assert not advance_self_reviewed_ticket(task, ticket)
        else:
            if reason == "missing":
                checkout.rename(tmp_path / "gone")
            else:
                sibling = linked_test_checkout(ticket, tmp_path / "sibling")
                ticket.worktrees.filter(extra__worktree_path=str(sibling)).update(repo_path="sample/other")
                run_git(sibling, "commit", "--allow-empty", "-m", "different repository")
                head = head_sha(str(sibling))
            task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
            result = self_review_result("merge_safe", reviewed_sha=head)
            assert record_returned_review_envelope(task, result, phase="reviewing")
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED
