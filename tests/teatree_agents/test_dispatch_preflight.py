"""Dispatch preflight head-state resolution + maker-brief block, branch currency."""

import shutil
import tempfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase

from teatree.agents.dispatch_preflight import (
    PRE_MR_ROW_LINE,
    branch_currency_brief_lines,
    head_state_brief_lines,
    resolve_head_state,
    review_diff_brief_lines,
    round_brief_lines,
    rubric_brief_lines,
)
from teatree.agents.prompt import build_system_context
from teatree.agents.sdk_tool_map import sdk_disallowed_tools_for_phase
from teatree.core import overlay_loader
from teatree.core.merge.ticket_resolution import gated_ticket_for_review_task
from teatree.core.models import (
    AutoReviewDispatch,
    CriticVerdict,
    PullRequest,
    RedMrFixAttempt,
    ReviewVerdict,
    Session,
    Task,
    Ticket,
    Worktree,
    rubric_grading_rules,
)
from teatree.core.models.plan_artifact import PlanArtifact
from teatree.core.models.task_checkout import task_checkout_path
from teatree.core.models.types import AdequacySection, PlanAdequacy
from tests._git_repo import make_git_repo, run_git
from tests._overlay_hooks import hooked


def _worktree_with_commit(tmp: Path, *, subject: str) -> str:
    make_git_repo(tmp, default_branch="feat-x")
    (tmp / "f.txt").write_text("x\n")
    run_git(tmp, "add", "f.txt")
    run_git(tmp, "commit", "-q", "-m", subject)
    return str(tmp)


class TestResolveHeadState(TestCase):
    def test_none_when_ticket_has_no_worktree(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/1")
        session = Session.objects.create(ticket=ticket)
        task = Task.objects.create(ticket=ticket, session=session, phase="coding")
        assert resolve_head_state(task) is None

    def test_reads_head_commit_of_the_ticket_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _worktree_with_commit(Path(tmp), subject="feat: land the thing")
            ticket = Ticket.objects.create(issue_url="https://example.com/issues/2")
            Worktree.objects.create(ticket=ticket, repo_path=path, branch="feat-x", extra={"worktree_path": path})
            session = Session.objects.create(ticket=ticket)
            task = Task.objects.create(ticket=ticket, session=session, phase="coding")

            state = resolve_head_state(task)
            assert state is not None
            assert state.subject == "feat: land the thing"
            assert state.branch == "feat-x"
            assert len(state.sha) == 40
            assert state.committed_at is not None

    def test_none_when_worktree_path_is_not_a_git_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ticket = Ticket.objects.create(issue_url="https://example.com/issues/3")
            Worktree.objects.create(ticket=ticket, repo_path=tmp, branch="b", extra={"worktree_path": tmp})
            session = Session.objects.create(ticket=ticket)
            task = Task.objects.create(ticket=ticket, session=session, phase="coding")
            assert resolve_head_state(task) is None


class TestTheBriefReadsTheCheckoutTheRunExecutesIn(TestCase):
    def test_a_wrong_origin_checkout_before_the_matching_one_is_neither_briefed_nor_run_in(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ticket = Ticket.objects.create(issue_url="https://example.com/issues/4", repos=["acme/widgets"])
            paths: dict[str, str] = {}
            for branch, origin in (("wrong", "other/widgets"), ("right", "acme/widgets")):
                checkout = Path(tmp) / branch
                make_git_repo(checkout, default_branch=branch)
                run_git(checkout, "remote", "add", "origin", f"https://example.com/{origin}.git")
                Worktree.objects.create(
                    ticket=ticket, repo_path="acme/widgets", branch=branch, extra={"worktree_path": str(checkout)}
                )
                paths[branch] = str(checkout)
            task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")

            state = resolve_head_state(task)

            assert task_checkout_path(task) == paths["right"]
            assert state is not None
            assert state.branch == "right"


class TestHeadStateBriefLines(TestCase):
    def test_waived_merge_item_is_not_sent_as_a_coder_finding(self) -> None:
        ticket = Ticket.objects.create(
            issue_url="https://example.com/issues/5330",
            extra={"merge_item_waivers": {"test_value": {"waived_by": "slack:owner", "reason": "accepted"}}},
        )
        session = Session.objects.create(ticket=ticket)
        task = Task.objects.create(ticket=ticket, session=session, phase="coding")
        CriticVerdict.objects.create(
            ticket=ticket,
            transition="merge",
            head_sha="a" * 40,
            grader_identity="critic",
            items=[
                {"slug": "test_value", "status": "fail", "citation": "waived test"},
                {"slug": "cleanliness", "status": "fail", "citation": "live finding"},
            ],
        )

        block = "\n".join(round_brief_lines(task))
        assert "waived test" not in block
        assert "live finding" in block

    def test_review_findings_debug_brief_inlines_every_standing_hold(self) -> None:
        pr_url = "https://github.com/example/repo/pull/8"
        head = "a" * 40
        ticket = Ticket.objects.create(issue_url="https://github.com/example/repo/issues/7")
        PullRequest.objects.create(ticket=ticket, url=pr_url, repo="example/repo", iid="8")
        RedMrFixAttempt.objects.create(pr_url=pr_url, head_sha=head, kind=RedMrFixAttempt.Kind.REVIEW_FINDINGS)
        for reviewer, summary in (("cold-reviewer-one", "first blocker"), ("cold-reviewer-two", "second blocker")):
            ReviewVerdict.objects.create(
                ticket=ticket,
                slug="example/repo",
                pr_id=8,
                reviewed_sha=head,
                verdict=ReviewVerdict.Verdict.HOLD,
                reviewer_identity=reviewer,
                reviewer_identity_normalized=reviewer,
                blast_class="logic",
                gh_verify_result="green",
                findings=[{"severity": "major", "kind": "blocking", "summary": summary, "file": "src/f.py", "line": 3}],
            )
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket),
            phase="debugging",
            execution_reason=f"Auto-scheduled review-findings fix — {pr_url}",
        )

        block = "\n".join(round_brief_lines(task))

        assert "first blocker" in block
        assert "second blocker" in block

    def test_activity_claim_brief_uses_real_review_head(self) -> None:
        pr_url = "https://github.com/example/repo/pull/18"
        head = "b" * 40
        ticket = Ticket.objects.create(issue_url="https://github.com/example/repo/issues/17")
        PullRequest.objects.create(ticket=ticket, url=pr_url, repo="example/repo", iid="18")
        RedMrFixAttempt.claim_activity(pr_url=pr_url, head_sha=head, note_id=42)
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket),
            phase="debugging",
            execution_reason=f"Auto-scheduled review-findings fix — {pr_url}",
        )

        block = "\n".join(round_brief_lines(task))

        assert f"OPEN REVIEW FINDINGS at {head}" in block

    def test_coding_round_names_standard_and_missing_measured_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _worktree_with_commit(Path(tmp), subject="fix: prior round")
            ticket = Ticket.objects.create(issue_url="https://example.com/issues/5330")
            Worktree.objects.create(ticket=ticket, repo_path=path, branch="feat-x", extra={"worktree_path": path})
            session = Session.objects.create(ticket=ticket)
            task = Task.objects.create(ticket=ticket, session=session, phase="coding")
            block = "\n".join(round_brief_lines(task))
            assert "Finding standard:" in block
            assert "review-evidence --expect-sha" in block
            assert "matrix result for each new or changed test" in block

    def test_empty_when_no_head_state(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/4")
        session = Session.objects.create(ticket=ticket)
        task = Task.objects.create(ticket=ticket, session=session, phase="coding")
        assert head_state_brief_lines(task) == ()

    def test_block_carries_sha_subject_and_build_on_directive(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _worktree_with_commit(Path(tmp), subject="feat: partial work")
            ticket = Ticket.objects.create(issue_url="https://example.com/issues/5")
            Worktree.objects.create(ticket=ticket, repo_path=path, branch="feat-x", extra={"worktree_path": path})
            session = Session.objects.create(ticket=ticket)
            task = Task.objects.create(ticket=ticket, session=session, phase="coding")

            block = "\n".join(head_state_brief_lines(task))
            assert "DISPATCH PREFLIGHT" in block
            assert "feat: partial work" in block
            assert "do NOT restart" in block

    def test_flags_commit_landed_after_trigger(self) -> None:
        # The commit is "now"; force the task's trigger timestamp to the past so
        # the commit is unambiguously after it — the maker is told work already
        # landed in this cycle.
        with tempfile.TemporaryDirectory() as tmp:
            path = _worktree_with_commit(Path(tmp), subject="feat: in-cycle commit")
            ticket = Ticket.objects.create(issue_url="https://example.com/issues/6")
            Worktree.objects.create(ticket=ticket, repo_path=path, branch="feat-x", extra={"worktree_path": path})
            session = Session.objects.create(ticket=ticket)
            task = Task.objects.create(ticket=ticket, session=session, phase="coding")
            Task.objects.filter(pk=task.pk).update(created_at=datetime.now(tz=UTC) - timedelta(days=1))
            task.refresh_from_db()

            block = "\n".join(head_state_brief_lines(task))
            assert "landed AFTER this dispatch" in block

    def test_flags_commit_predates_trigger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _worktree_with_commit(Path(tmp), subject="feat: old commit")
            ticket = Ticket.objects.create(issue_url="https://example.com/issues/7")
            Worktree.objects.create(ticket=ticket, repo_path=path, branch="feat-x", extra={"worktree_path": path})
            session = Session.objects.create(ticket=ticket)
            task = Task.objects.create(ticket=ticket, session=session, phase="coding")
            Task.objects.filter(pk=task.pk).update(created_at=datetime.now(tz=UTC) + timedelta(days=1))
            task.refresh_from_db()

            block = "\n".join(head_state_brief_lines(task))
            assert "HEAD predates this dispatch" in block


def _reviewing_worktree(tmp: Path) -> str:
    make_git_repo(tmp, default_branch="main")
    run_git(tmp, "update-ref", "refs/remotes/origin/main", "HEAD")
    run_git(tmp, "checkout", "-q", "-b", "feature")
    (tmp / "widget.py").write_text("def widget() -> int:\n    return 7\n")
    run_git(tmp, "add", "widget.py")
    run_git(tmp, "commit", "-q", "-m", "feat: add widget")
    return str(tmp)


class TestReviewDiffBriefLines(TestCase):
    def test_empty_when_ticket_has_no_worktree(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://example.com/issues/8")
        session = Session.objects.create(ticket=ticket)
        task = Task.objects.create(ticket=ticket, session=session, phase="reviewing")
        assert review_diff_brief_lines(task) == ()

    def test_empty_when_worktree_path_is_not_a_git_repo(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ticket = Ticket.objects.create(issue_url="https://example.com/issues/9")
            Worktree.objects.create(ticket=ticket, repo_path=tmp, branch="b", extra={"worktree_path": tmp})
            session = Session.objects.create(ticket=ticket)
            task = Task.objects.create(ticket=ticket, session=session, phase="reviewing")
            assert review_diff_brief_lines(task) == ()

    def test_block_carries_the_branch_diff_for_a_shell_denied_reviewer(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = _reviewing_worktree(Path(tmp))
            ticket = Ticket.objects.create(issue_url="https://example.com/issues/10")
            Worktree.objects.create(ticket=ticket, repo_path=path, branch="feature", extra={"worktree_path": path})
            session = Session.objects.create(ticket=ticket)
            task = Task.objects.create(ticket=ticket, session=session, phase="reviewing")

            block = "\n".join(review_diff_brief_lines(task))
            assert "DIFF UNDER REVIEW" in block
            assert "widget.py" in block
            assert "def widget" in block

    def test_the_shell_wording_agrees_with_the_phases_actual_tool_grant(self) -> None:
        for phase, says_no_shell in (("reviewing", False), ("critic_reviewing", True)):
            with self.subTest(phase=phase), tempfile.TemporaryDirectory() as tmp:
                path = _reviewing_worktree(Path(tmp))
                ticket = Ticket.objects.create(issue_url=f"https://example.com/issues/{phase}")
                Worktree.objects.create(ticket=ticket, repo_path=path, branch="feature", extra={"worktree_path": path})
                task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)

                block = "\n".join(review_diff_brief_lines(task))

                assert ("this phase has no shell" in block) is says_no_shell
                assert ("Bash" in sdk_disallowed_tools_for_phase(phase)) is says_no_shell


_SLUG = "souliane/teatree"
_PR_ID = 7788
_HEAD = "e" * 40
_RUBRIC_AC = ["the brief lists every criterion", "an unlisted criterion cannot be graded"]


def _reviewing_task_for_pr(*, pr_id: int = _PR_ID) -> Task:
    dispatch = AutoReviewDispatch.enqueue(
        slug=_SLUG,
        pr_id=pr_id,
        head_sha=_HEAD,
        pr_url=f"https://github.com/{_SLUG}/pull/{pr_id}",
        overlay="teatree",
    )
    assert dispatch is not None
    task = dispatch.task
    assert task is not None
    return task


def _delivering_ticket(*, criteria: list[str] | None, pr_id: int = _PR_ID) -> Ticket:
    ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
    PullRequest.objects.create(
        ticket=ticket,
        overlay="t3-teatree",
        url=f"https://github.com/{_SLUG}/pull/{pr_id}",
        repo=_SLUG,
        iid=str(pr_id),
    )
    if criteria is not None:
        PlanArtifact.record(
            ticket=ticket,
            plan_text="list the rubric in the reviewing brief",
            recorded_by="planner",
            base_sha="f" * 40,
            adequacy=PlanAdequacy(
                design=AdequacySection(content="render the criteria"),
                integration_seams=AdequacySection(content=["src/teatree/agents/phase_blocks.py"]),
                edge_cases=AdequacySection(content=["a PR no ticket owns"]),
                test_strategy=AdequacySection(content="this module"),
                acceptance_criteria=AdequacySection(content=criteria),
            ),
        )
    return ticket


class TestRubricBriefLines(TestCase):
    """A reviewer told to grade a checklist it was never shown cannot grade it."""

    def test_every_criterion_is_listed_with_its_ordinal(self) -> None:
        ticket = _delivering_ticket(criteria=_RUBRIC_AC)
        block = "\n".join(rubric_brief_lines(_reviewing_task_for_pr()))

        assert f"TICKET RUBRIC (ticket {ticket.pk})" in block
        for ordinal, text in enumerate(_RUBRIC_AC):
            assert f"#{ordinal} {text}" in block
        header = next(line for line in block.splitlines() if line.startswith("TICKET RUBRIC"))
        assert '"text_hash": "<hash from brief>"' in header
        for criterion in ticket.rubrics.get().criteria.all():
            assert f"[text_hash {criterion.text_hash}]" in block

    def test_a_pr_no_ticket_owns_carries_no_block(self) -> None:
        assert rubric_brief_lines(_reviewing_task_for_pr()) == ()

    def test_a_ticket_with_no_rubric_carries_no_block(self) -> None:
        _delivering_ticket(criteria=None)
        assert rubric_brief_lines(_reviewing_task_for_pr()) == ()

    def test_the_block_resolves_the_same_ticket_the_recorder_grades(self) -> None:
        # Same resolver on both sides, so the brief can never list a rubric the
        # recorder would not stamp — a reviewer shown criteria nobody consumes.
        ticket = _delivering_ticket(criteria=_RUBRIC_AC)
        task = _reviewing_task_for_pr()

        assert gated_ticket_for_review_task(task) == ticket
        assert f"ticket {ticket.pk}" in "\n".join(rubric_brief_lines(task))

    def test_a_pre_mr_self_review_grades_the_local_receipt_and_defers_the_rows_only_the_open_mr_can_prove(self) -> None:
        ticket = _delivering_ticket(criteria=[*_RUBRIC_AC, "The CI pipeline at the MR head SHA has status success."])
        ticket.pull_requests.all().delete()
        ticket.state = Ticket.State.TESTED
        ticket.save(update_fields=["state"])
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")

        block = "\n".join(rubric_brief_lines(task))

        assert f"TICKET RUBRIC (ticket {ticket.pk})" in block
        assert PRE_MR_ROW_LINE in block
        assert PRE_MR_ROW_LINE in build_system_context(task, skills=[])
        assert "carried to shipping" not in block
        assert "verify-gates receipt" in block
        assert rubric_grading_rules.DEFERRED_ROW_RULE in block

    def test_the_header_of_a_pre_mr_review_offers_deferred_beside_pass_and_fail(self) -> None:
        ticket = _delivering_ticket(criteria=_RUBRIC_AC)
        ticket.pull_requests.all().delete()
        ticket.state = Ticket.State.TESTED
        ticket.save(update_fields=["state"])
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")

        header = next(line for line in rubric_brief_lines(task) if line.startswith("TICKET RUBRIC"))

        assert '"status": "pass"|"fail"|"deferred"' in header

    def test_the_header_of_a_review_of_an_open_pr_offers_only_pass_and_fail(self) -> None:
        _delivering_ticket(criteria=_RUBRIC_AC)

        header = next(line for line in rubric_brief_lines(_reviewing_task_for_pr()) if line.startswith("TICKET RUBRIC"))

        assert '"status": "pass"|"fail"' in header
        assert "deferred" not in header

    def test_a_review_of_an_open_pr_keeps_the_grade_every_criterion_rule(self) -> None:
        _delivering_ticket(criteria=_RUBRIC_AC)
        assert PRE_MR_ROW_LINE not in "\n".join(rubric_brief_lines(_reviewing_task_for_pr()))


def _remote_and_clone(root: Path) -> tuple[Path, Path]:
    """A bare ``origin`` holding ``main``, plus a clone checked out on a feature branch."""
    seed = make_git_repo(root / "seed", default_branch="main")
    (seed / "a.txt").write_text("base\n")
    run_git(seed, "add", "a.txt")
    run_git(seed, "commit", "-q", "-m", "seed a.txt")
    bare = root / "remote.git"
    run_git(root, "clone", "-q", "--bare", str(seed), str(bare))
    clone = root / "clone"
    run_git(root, "clone", "-q", str(bare), str(clone))
    run_git(clone, "checkout", "-q", "-b", "feat-x")
    return bare, clone


def _push_to_remote(root: Path, bare: Path, *, filename: str, content: str, branch: str = "main") -> None:
    push = root / f"push-{branch.replace('/', '-')}-{filename}"
    run_git(root, "clone", "-q", str(bare), str(push))
    run_git(push, "checkout", "-q", "-B", branch)
    (push / filename).write_text(content)
    run_git(push, "add", filename)
    run_git(push, "commit", "-q", "-m", f"advance {filename}")
    run_git(push, "push", "-q", "origin", branch)


def _commit_on_branch(clone: Path, *, filename: str, content: str) -> None:
    (clone / filename).write_text(content)
    run_git(clone, "add", filename)
    run_git(clone, "commit", "-q", "-m", f"branch edit {filename}")


def _currency_task(clone: Path, *, issue: str, extra: dict | None = None) -> Task:
    ticket = Ticket.objects.create(issue_url=issue, extra=extra or {})
    Worktree.objects.create(ticket=ticket, repo_path=str(clone), branch="feat-x", extra={"worktree_path": str(clone)})
    session = Session.objects.create(ticket=ticket)
    return Task.objects.create(ticket=ticket, session=session, phase="testing")


class TestBranchCurrencyBriefLines(TestCase):
    """Dream gap: a testing dispatch must carry a fetched mergeability verdict."""

    def test_conflicting_branch_names_the_path_and_prescribes_merge_not_rebase(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare, clone = _remote_and_clone(root)
            _commit_on_branch(clone, filename="a.txt", content="branch side\n")
            _push_to_remote(root, bare, filename="a.txt", content="main side\n")

            brief = "\n".join(branch_currency_brief_lines(_currency_task(clone, issue="https://e.test/i/1")))

            assert "CONFLICTS on: a.txt" in brief
            assert "git merge --no-edit origin/main" in brief
            assert "NEVER rebase" in brief

    def test_behind_but_clean_prescribes_the_merge_and_its_push_so_no_old_base_is_worked_on(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare, clone = _remote_and_clone(root)
            _commit_on_branch(clone, filename="a.txt", content="branch side\n")
            _push_to_remote(root, bare, filename="b.txt", content="unrelated\n")

            brief = "\n".join(branch_currency_brief_lines(_currency_task(clone, issue="https://e.test/i/2")))

            assert "1 commit(s) behind origin/main and merges clean." in brief
            assert "git merge --no-edit origin/main" in brief
            assert "NEVER rebase" in brief
            assert "push the merged head" in brief
            assert "CONFLICTS" not in brief

    def test_behind_but_clean_with_an_overlay_reason_prescribes_the_merge_and_the_push(self) -> None:
        reason = SimpleNamespace(target_merge_reason=lambda _worktree, target: f"the overlay needs {target}")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare, clone = _remote_and_clone(root)
            _commit_on_branch(clone, filename="a.txt", content="branch side\n")
            _push_to_remote(root, bare, filename="b.txt", content="unrelated\n")
            task = _currency_task(clone, issue="https://e.test/i/5")

            with patch.object(
                overlay_loader, "get_all_overlays", return_value={"x": hooked(SimpleNamespace(), reason)}
            ):
                brief = "\n".join(branch_currency_brief_lines(task))

            assert "1 commit(s) behind origin/main and merges clean, but the overlay needs origin/main." in brief
            assert "git merge --no-edit origin/main" in brief
            assert "push the merged head" in brief

    def test_an_overlay_with_no_reason_still_prescribes_the_merge(self) -> None:
        silent = SimpleNamespace(target_merge_reason=lambda _worktree, _target: "")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare, clone = _remote_and_clone(root)
            _push_to_remote(root, bare, filename="b.txt", content="unrelated\n")
            _commit_on_branch(clone, filename="a.txt", content="branch side\n")
            task = _currency_task(clone, issue="https://e.test/i/6")

            with patch.object(
                overlay_loader, "get_all_overlays", return_value={"x": hooked(SimpleNamespace(), silent)}
            ):
                brief = "\n".join(branch_currency_brief_lines(task))

            assert "merges clean." in brief
            assert "git merge --no-edit origin/main" in brief

    def test_current_branch_states_the_check_ran(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            _, clone = _remote_and_clone(Path(tmp))

            brief = "\n".join(branch_currency_brief_lines(_currency_task(clone, issue="https://e.test/i/3")))

            assert "feat-x is current with origin/main (fetched at dispatch)." in brief
            assert "UNVERIFIED" not in brief

    def test_no_worktree_is_loud_not_empty(self) -> None:
        ticket = Ticket.objects.create(issue_url="https://e.test/i/4")
        session = Session.objects.create(ticket=ticket)
        task = Task.objects.create(ticket=ticket, session=session, phase="testing")

        lines = branch_currency_brief_lines(task)

        assert lines != ()
        assert "UNVERIFIED — no ticket worktree materialised at dispatch." in "\n".join(lines)

    def test_failed_fetch_is_unverified_never_current(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bare, clone = _remote_and_clone(Path(tmp))
            shutil.rmtree(bare)

            brief = "\n".join(branch_currency_brief_lines(_currency_task(clone, issue="https://e.test/i/5")))

            assert "UNVERIFIED" in brief
            assert "is current with" not in brief

    def test_ticket_target_override_is_honoured_over_origin_main(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bare, clone = _remote_and_clone(root)
            _push_to_remote(root, bare, filename="b.txt", content="on the integration branch\n", branch="release/x")

            task = _currency_task(clone, issue="https://e.test/i/6", extra={"target_branch": "release/x"})
            brief = "\n".join(branch_currency_brief_lines(task))

            assert "origin/release/x" in brief
            assert "origin/main" not in brief

    def test_a_non_git_worktree_renders_unverified_without_raising(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brief = "\n".join(branch_currency_brief_lines(_currency_task(Path(tmp), issue="https://e.test/i/7")))

            assert "UNVERIFIED" in brief
