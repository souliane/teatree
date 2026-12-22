"""A completion or a ship reads its git before the write window, so no git command runs inside it."""

import ast
import os
import subprocess
from collections import Counter
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.db import transaction
from django.test import TransactionTestCase
from django.utils import timezone

import teatree
from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.gates.dod_gate import E2E_EVIDENCE_PENDING_KEY
from teatree.core.gates.e2e_waiver import record_e2e_waiver
from teatree.core.gates.review_request_guard import canonical_mr_url
from teatree.core.management.commands._ship.exec import _do_ship_transition
from teatree.core.models import (
    PullRequest,
    ReviewRequestPost,
    Session,
    Task,
    TaskAttempt,
    Ticket,
    Worktree,
    git_outside_the_lock,
    ticket_e2e_route,
)
from teatree.core.models import task as task_model
from teatree.core.models.blocked_step import parked_question
from teatree.core.models.task_phase_disposition import PHASE_ACTING_STATES
from teatree.core.models.ticket_retest import TESTED_HEAD_KEY
from teatree.loop.scanners.pr_approvals import adopt_recorded_review_requests
from teatree.started_tickets import adoption, phases
from teatree.started_tickets.window import run_in_window
from teatree.started_tickets.workspace import Checkout
from teatree.utils.git_replay import GitFactMissingError, GitReplay, replay_round
from tests._admission_walk import tasks_saved_without_admission_walk
from tests._cleanup_proof_kit import install_recording_git
from tests._git_forge_fixtures import GitForge
from tests._merge_chain_fixtures import planned_ticket
from tests._published_e2e_requests import publish_e2e_checkout, published_e2e_requests
from tests.teatree_core._self_review_helpers import completed_self_review, self_review_result
from tests.teatree_core.conftest import record_maker_review_for_test, record_review_context_for_test

pytestmark = pytest.mark.usefixtures("e2e_scene", published_e2e_requests.__name__)

CLIENT = "example-group/example-client"
VISIBLE = "libs/feature/src/lib/page.ts"
PASSED_TESTS = {"summary": "ran the suite", "tests_run": [{"name": "suite", "passed": True}], "tests_passed": 1}
CODED = {"summary": "fix committed", "files_modified": [{"path": "libs/feature/src/lib/fix.ts", "action": "added"}]}
SIBLING_REPOS = ("example-translations", "example-product")
WALK_GROUPS = 3
_SRC = Path(teatree.__file__).parent
_TRANSITION_CALLERS = {
    "core/management/commands/lifecycle.py": "visit-phase opens its window inside the read of the phase it visits",
    "core/management/commands/_ship/exec.py": "pr create opens both of its windows inside read_git_before_shipping",
    "core/models/task_phase_disposition.py": "shipping completion and replay windows open inside the read",
    "core/models/task_testing_gate.py": "testing completion and replay windows open inside the read",
    "core/models/ticket.py": "test() schedules what follows testing inside its own window",
    "core/models/ticket_scheduling.py": "complete_ship_after_pr_open, run only inside the pr create window",
    "started_tickets/phases.py": "the sweep schedules what follows testing inside the read",
}
_READERS = {
    "core/management/commands/lifecycle.py",
    "core/management/commands/_ship/exec.py",
    "core/management/commands/_tasks_part_commands.py",
    "core/managers_task_sweeps.py",
    "core/models/git_outside_the_lock.py",
    "core/models/task.py",
    "core/models/task_attempt_settlement.py",
    "core/runners/ship_take_back.py",
    "core/task_parts/advance.py",
    "started_tickets/ladder.py",
    "started_tickets/phases.py",
    "started_tickets/review_preflight.py",
}


class _GitForgeWhereGitIsRefusedInTheWriteWindow(TransactionTestCase):
    fakes_the_self_review = True
    other_repos: tuple[str, ...] = ()

    @pytest.fixture(autouse=True)
    def _checkout_root(self, tmp_path: Path) -> None:
        self.root = tmp_path

    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ, FACTORY_WRITE_GUARD="raise"))
        if self.fakes_the_self_review:
            self.enterContext(patch("teatree.core.models.self_review.SelfReview.owed_before_open", return_value=""))
        self.forge = self._pushed_forge("client", VISIBLE)
        self.head = self.forge.head
        self.others = {repo: self._pushed_forge(repo, f"src/{repo}.py") for repo in self.other_repos}

    def _pushed_forge(self, name: str, changed: str) -> GitForge:
        forge = GitForge(self.root / name)
        forge.commit({"README.txt": "base"})
        forge.checkout("feature", new=True)
        forge.commit({changed: "changed"})
        forge._git("config", "teatree.targetBranch", "refs/heads/main")
        origin = self.root / f"{name}.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        forge._git("remote", "add", "origin", str(origin))
        forge._git("push", "-q", "-u", "origin", "main", "feature")
        return forge

    def _ticket(self, state: str, *, opened: bool = True) -> Ticket:
        ticket = planned_ticket(state)
        for repo, forge in {"example-client": self.forge, **self.others}.items():
            Worktree.objects.create(
                overlay="t3-teatree",
                ticket=ticket,
                repo_path=repo,
                branch="feature",
                extra={"worktree_path": str(forge.root)},
            )
        if not opened:
            return ticket
        request = PullRequest.objects.create(
            ticket=ticket,
            overlay="t3-teatree",
            url=f"https://gitlab.com/{CLIENT}/-/merge_requests/{ticket.pk}",
            repo=CLIENT,
            iid=str(ticket.pk),
        )
        publish_e2e_checkout(request.url, str(self.forge.root))
        return ticket

    @staticmethod
    def _task(ticket: Ticket, phase: str) -> Task:
        session = Session.objects.create(ticket=ticket, agent_id=phase)
        for visited in ("testing", "reviewing", "retro"):
            session.visit_phase(visited)
        return Task.objects.create(ticket=ticket, session=session, phase=phase)

    @staticmethod
    def _e2e_tasks(ticket: Ticket) -> list[Task]:
        return list(Task.objects.filter(ticket=ticket, phase="e2e"))

    def _held(self, ticket: Ticket) -> Task:
        return completed_self_review(ticket, "hold", reviewed_sha=self.head)

    def _fix_round(self, ticket: Ticket, hold: Task) -> Task:
        """A completed fix round of *hold* that committed nothing: the checkout is still at the commit it judged."""
        fix_round = self._task(ticket, "coding")
        TaskAttempt.objects.create(task=fix_round, exit_code=0, result=CODED)
        Task.objects.filter(pk=fix_round.pk).update(
            status=Task.Status.COMPLETED, parent_task=hold, created_at=timezone.now() + timedelta(seconds=5)
        )
        fix_round.refresh_from_db()
        return fix_round


class TestAShippingCompletionReadsItsSelfReviewCarryBeforeTheWriteWindow(_GitForgeWhereGitIsRefusedInTheWriteWindow):
    fakes_the_self_review = False

    def _merge_main_in(self) -> str:
        self.forge.checkout("main")
        self.forge.commit({"README.txt": "main moves"})
        self.forge._git("push", "-q", "origin", "main")
        self.forge.checkout("feature")
        self.forge._git("merge", "-q", "--no-edit", "main")
        self.forge._git("push", "-q", "origin", "feature")
        return self.forge.head

    def test_reviews_of_a_head_that_only_merged_main_in_ship_it_with_no_git_inside_the_window(self) -> None:
        ticket = self._ticket(Ticket.State.SELF_REVIEWED)
        for _ in range(6):
            completed_self_review(ticket, "merge_safe", reviewed_sha=self.head)
        self.head = self._merge_main_in()
        publish_e2e_checkout(ticket.pull_requests.get().url, str(self.forge.root))
        task = self._task(ticket, "shipping")
        task.claim(claimed_by="loop-slot")

        with patch.object(git_outside_the_lock, "GIT_REPLAY_ROUNDS", 3):
            attempt = record_result_envelope(
                task, {"summary": "opened the PR", "commands_executed": ["t3 teatree pr create"]}, phase="shipping"
            )

        assert attempt.error == ""
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PR_OPENED


class TestATransitionReadsItsGitBeforeTheWriteWindow(_GitForgeWhereGitIsRefusedInTheWriteWindow):
    def _assert_shipped_with_one_e2e_task(self, ticket: Ticket) -> None:
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.PR_OPENED
        [e2e] = self._e2e_tasks(ticket)
        assert self.head[:12] in e2e.execution_reason

    def test_the_shipping_run_reaches_pr_opened_and_queues_its_e2e(self) -> None:
        ticket = self._ticket(Ticket.State.SELF_REVIEWED)
        task = self._task(ticket, "shipping")
        task.claim(claimed_by="loop-slot")

        with patch.object(git_outside_the_lock, "GIT_REPLAY_ROUNDS", 3):
            record_result_envelope(
                task, {"summary": "opened the PR", "commands_executed": ["t3 teatree pr create"]}, phase="shipping"
            )

        self._assert_shipped_with_one_e2e_task(ticket)

    def test_pr_create_reaches_pr_opened_and_queues_its_e2e(self) -> None:
        ticket = self._ticket(Ticket.State.SELF_REVIEWED)

        assert _do_ship_transition(ticket, "") is None

        self._assert_shipped_with_one_e2e_task(ticket)

    def test_a_replayed_shipping_completion_reaches_pr_opened_and_queues_its_e2e(self) -> None:
        ticket = self._ticket(Ticket.State.SELF_REVIEWED)
        Task.objects.filter(pk=self._task(ticket, "shipping").pk).update(status=Task.Status.COMPLETED)

        assert Task.objects.replay_orphaned_transitions() == 1

        self._assert_shipped_with_one_e2e_task(ticket)

    def test_the_testing_run_reaches_tested_and_queues_its_e2e(self) -> None:
        ticket = self._ticket(Ticket.State.CODED)
        task = self._task(ticket, "testing")
        task.claim(claimed_by="loop-slot")

        with patch.object(git_outside_the_lock, "GIT_REPLAY_ROUNDS", 3):
            record_result_envelope(task, PASSED_TESTS, phase="testing")

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED
        assert len(self._e2e_tasks(ticket)) == 1

    def test_a_testing_visit_by_hand_reaches_tested_and_queues_its_e2e(self) -> None:
        ticket = self._ticket(Ticket.State.CODED)
        ticket.worktrees.get().merge_extra(set_keys={"test_command_head": self.head})

        call_command("lifecycle", "visit-phase", str(ticket.pk), "testing", agent_id="tester")

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.TESTED
        assert len(self._e2e_tasks(ticket)) == 1

    def test_an_adopted_review_request_keeps_its_stamp_and_moves_the_ticket(self) -> None:
        ticket = self._ticket(Ticket.State.PR_OPENED)
        ticket.repos = ["example-client"]
        ticket.save()
        ticket.merge_extra(set_keys={E2E_EVIDENCE_PENDING_KEY: True})
        assert record_e2e_waiver(ticket, self.head, approver="slack:U0ADMIN", reason="an admin waived it on its card")
        pr = PullRequest.objects.get(ticket=ticket)
        ReviewRequestPost.objects.create(
            mr_url=canonical_mr_url(pr.url),
            overlay="t3-teatree",
            slack_channel_id="C1",
            slack_thread_ts="1794375000.000100",
        )

        adopt_recorded_review_requests([pr])

        pr.refresh_from_db()
        ticket.refresh_from_db()
        assert pr.review_requested_at is not None
        assert ticket.state == Ticket.State.REVIEW_REQUESTED


def _calls(tree: ast.Module, names: set[str]) -> bool:
    return any(
        isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in names
        for node in ast.walk(tree)
    )


def _names(tree: ast.Module, wanted: str) -> bool:
    return any(
        (isinstance(node, ast.Name) and node.id == wanted)
        or (isinstance(node, ast.alias) and node.name == wanted)
        or (isinstance(node, ast.Attribute) and node.attr == wanted)
        for node in ast.walk(tree)
    )


def _sites(found: Callable[[ast.Module], bool]) -> set[str]:
    return {
        path.relative_to(_SRC).as_posix()
        for path in sorted(_SRC.rglob("*.py"))
        if found(ast.parse(path.read_text(encoding="utf-8")))
    }


class TestACompletionOnAThreeCheckoutTicketRunsNoGitInsideItsWindow(_GitForgeWhereGitIsRefusedInTheWriteWindow):
    other_repos = SIBLING_REPOS

    def test_a_review_of_a_tested_ticket_reaches_self_reviewed_and_queues_its_shipping(self) -> None:
        ticket = self._ticket(Ticket.State.TESTED, opened=False)
        record_review_context_for_test(ticket)
        record_maker_review_for_test(ticket, self.head)
        task = self._task(ticket, "reviewing")
        task.claim(claimed_by="loop-slot")

        with patch.object(git_outside_the_lock, "GIT_REPLAY_ROUNDS", 1):
            attempt = record_result_envelope(
                task, self_review_result("merge_safe", reviewed_sha=self.head), phase="reviewing"
            )

        assert attempt.error == ""
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert Task.objects.filter(ticket=ticket, phase="shipping").count() == 1

    def test_a_review_of_a_tested_ticket_reached_by_the_sweep_moves_it_on(self) -> None:
        ticket = self._ticket(Ticket.State.TESTED, opened=False)
        record_review_context_for_test(ticket)
        record_maker_review_for_test(ticket, self.head)
        review = self._task(ticket, "reviewing")
        TaskAttempt.objects.create(
            task=review, exit_code=0, result=self_review_result("merge_safe", reviewed_sha=self.head)
        )
        Task.objects.filter(pk=review.pk).update(status=Task.Status.COMPLETED)

        assert Task.objects.replay_orphaned_transitions() == 1

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.SELF_REVIEWED
        assert Task.objects.filter(ticket=ticket, phase="shipping").count() == 1

    def test_a_fix_round_on_a_tested_ticket_whose_head_moved_sends_it_back_to_testing(self) -> None:
        ticket = self._ticket(Ticket.State.TESTED, opened=False)
        ticket.merge_extra(set_keys={TESTED_HEAD_KEY: self.head})
        self.forge.commit({"libs/feature/src/lib/fix.ts": "fixed"})
        self.forge._git("push", "-q", "origin", "feature")
        task = self._task(ticket, "coding")
        task.claim(claimed_by="loop-slot")

        with patch.object(git_outside_the_lock, "GIT_REPLAY_ROUNDS", 1):
            attempt = record_result_envelope(task, CODED, phase="coding")

        assert attempt.error == ""
        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED
        assert Task.objects.filter(ticket=ticket, phase="testing", status=Task.Status.PENDING).count() == 1


def _phase_group(group: int) -> list[str]:
    return sorted(task_model._PHASE_ADVANCES)[group::WALK_GROUPS]


class TestEveryAdvancingPhaseReadsItsGitBeforeItsWindow(_GitForgeWhereGitIsRefusedInTheWriteWindow):
    fakes_the_self_review = False

    def _result(self, phase: str) -> dict[str, object]:
        reviewed = self_review_result("merge_safe", reviewed_sha=self.head)
        return {"testing": PASSED_TESTS, "coding": CODED, "reviewing": reviewed, "e2e_reviewing": reviewed}.get(
            phase, {"summary": "done"}
        )

    def _completed(self, ticket: Ticket, phase: str, *, held: bool) -> Task:
        """A completed *phase* task; beside a held review, the review itself or a fix round that committed nothing."""
        hold = self._held(ticket) if held else None
        if hold is not None and phase == "reviewing":
            return hold
        if hold is not None and phase == "coding":
            return self._fix_round(ticket, hold)
        task = self._task(ticket, phase)
        TaskAttempt.objects.create(task=task, exit_code=0, result=self._result(phase))
        Task.objects.filter(pk=task.pk).update(status=Task.Status.COMPLETED)
        task.refresh_from_db()
        return task

    def _asked_inside_the_window(self, phase: str, state: str, *, opened: bool = False, held: bool = False) -> str:
        """What a completed *phase* task's transition in *state* asked of git that its read-ahead did not read."""
        with tasks_saved_without_admission_walk():
            ticket = self._ticket(state, opened=opened)
            record_review_context_for_test(ticket)
            record_maker_review_for_test(ticket, self.head)
            task = self._completed(ticket, phase, held=held)
        replay, refused = GitReplay(), ""
        with ticket.read_git_before_completing(phase), transaction.atomic():
            with replay_round(replay):
                try:
                    task._apply_phase_transition()
                except GitFactMissingError:
                    pass
                except Exception as error:  # reported, so a broken setup cannot pass as a clean window
                    refused = f"raised {error!r}"
            transaction.set_rollback(True)
        return f"missing {replay.pending[0]!r}" if replay.pending else refused

    def _asked_in_any_state(
        self, group: int, *, opened: bool = False, held: bool = False
    ) -> dict[tuple[str, str], str]:
        return {
            (phase, state): ask
            for phase in _phase_group(group)
            for state in Ticket.State.values
            if (ask := self._asked_inside_the_window(phase, state, opened=opened, held=held))
        }

    def test_no_completion_in_any_state_asks_for_git_it_did_not_read_ahead_in_phase_group_0(self) -> None:
        assert self._asked_in_any_state(0, opened=False) == {}

    def test_no_completion_in_any_state_asks_for_git_it_did_not_read_ahead_in_phase_group_1(self) -> None:
        assert self._asked_in_any_state(1, opened=False) == {}

    def test_no_completion_in_any_state_asks_for_git_it_did_not_read_ahead_in_phase_group_2(self) -> None:
        assert self._asked_in_any_state(2, opened=False) == {}

    def test_no_completion_of_an_opened_ticket_in_any_state_asks_for_git_it_did_not_read_ahead_in_phase_group_0(
        self,
    ) -> None:
        assert self._asked_in_any_state(0, opened=True) == {}

    def test_no_completion_of_an_opened_ticket_in_any_state_asks_for_git_it_did_not_read_ahead_in_phase_group_1(
        self,
    ) -> None:
        assert self._asked_in_any_state(1, opened=True) == {}

    def test_no_completion_of_an_opened_ticket_in_any_state_asks_for_git_it_did_not_read_ahead_in_phase_group_2(
        self,
    ) -> None:
        assert self._asked_in_any_state(2, opened=True) == {}

    def test_no_completion_beside_a_held_code_review_in_any_state_asks_for_git_it_did_not_read_ahead_in_phase_group_0(
        self,
    ) -> None:
        assert self._asked_in_any_state(0, held=True) == {}

    def test_no_completion_beside_a_held_code_review_in_any_state_asks_for_git_it_did_not_read_ahead_in_phase_group_1(
        self,
    ) -> None:
        assert self._asked_in_any_state(1, held=True) == {}

    def test_no_completion_beside_a_held_code_review_in_any_state_asks_for_git_it_did_not_read_ahead_in_phase_group_2(
        self,
    ) -> None:
        assert self._asked_in_any_state(2, held=True) == {}

    def test_the_pin_sees_every_completion_that_reads_git_when_nothing_is_read_ahead(self) -> None:
        reading = {
            ("coding", Ticket.State.PLAN_RECORDED),
            ("testing", Ticket.State.CODED),
            ("reviewing", Ticket.State.TESTED),
            ("shipping", Ticket.State.SELF_REVIEWED),
        }

        with patch.dict(ticket_e2e_route._TRANSITION_READS, clear=True):
            unread = {pair for pair in reading if self._asked_inside_the_window(*pair).startswith("missing ")}

        assert unread == reading

    def test_reading_ahead_fails_no_completion_whatever_the_ticket_looks_like(self) -> None:
        opened, reviewer = self._ticket(Ticket.State.NOT_STARTED), self._ticket(Ticket.State.NOT_STARTED, opened=False)
        Ticket.objects.filter(pk=reviewer.pk).update(role=Ticket.Role.REVIEWER)
        PullRequest.objects.create(
            ticket=reviewer,
            overlay="t3-teatree",
            url=f"https://gitlab.com/{CLIENT}/-/merge_requests/{reviewer.pk}",
            repo=CLIENT,
            iid=str(reviewer.pk),
        )
        shapes = {
            "opened": opened,
            "reviewer": reviewer,
            "rowless": planned_ticket(Ticket.State.NOT_STARTED),
            "unplanned": planned_ticket(planned=False),
        }
        failed = {}

        for shape, ticket in shapes.items():
            for state in Ticket.State.values:
                Ticket.objects.filter(pk=ticket.pk).update(state=state)
                ticket.refresh_from_db()
                for phase in task_model._PHASE_ADVANCES:
                    try:
                        with ticket.read_git_before_completing(phase):
                            pass
                    except Exception as error:  # collected, so one run names every failing shape
                        failed[shape, state, phase] = repr(error)

        assert failed == {}


class TestTheReplaySweepReadsNoGitForACompletionItsTicketHasMovedPast(_GitForgeWhereGitIsRefusedInTheWriteWindow):
    @pytest.fixture(autouse=True)
    def _recording_git(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.git_calls = install_recording_git(tmp_path, monkeypatch)

    def test_a_pass_over_tickets_resting_past_their_newest_completion_runs_no_git(self) -> None:
        resting = {
            "shipping": self._ticket(Ticket.State.PR_OPENED),
            "reviewing": self._ticket(Ticket.State.REVIEW_REQUESTED),
            "coding": self._ticket(Ticket.State.CODED, opened=False),
        }
        for phase, ticket in resting.items():
            Task.objects.filter(pk=self._task(ticket, phase).pk).update(status=Task.Status.COMPLETED)
        before = len(self.git_calls())

        assert Task.objects.replay_orphaned_transitions() == 0
        assert self.git_calls()[before:] == []

    def test_a_pass_over_tickets_whose_newest_completion_queued_its_follow_up_runs_no_git(self) -> None:
        followed = {
            "planning": (Ticket.State.PLAN_RECORDED, "coding"),
            "reviewing": (Ticket.State.SELF_REVIEWED, "shipping"),
        }
        for phase, (state, follow_up) in followed.items():
            completed = self._task(self._ticket(state, opened=False), phase)
            Task.objects.filter(pk=completed.pk).update(status=Task.Status.COMPLETED)
            Task.objects.create(
                ticket=completed.ticket, session=completed.session, phase=follow_up, parent_task=completed
            )
        before = len(self.git_calls())

        assert Task.objects.replay_orphaned_transitions() == 0
        assert self.git_calls()[before:] == []

    def test_a_held_review_and_a_stalled_fix_round_leave_a_steady_pass_only_their_head_reads(self) -> None:
        held = self._ticket(Ticket.State.TESTED, opened=False)
        self._held(held)
        stalled = self._ticket(Ticket.State.TESTED, opened=False)
        self._fix_round(stalled, self._held(stalled))

        Task.objects.replay_orphaned_transitions()
        first = len(self.git_calls())
        Task.objects.replay_orphaned_transitions()
        steady = len(self.git_calls())
        Task.objects.replay_orphaned_transitions()

        commands = [_git_command(call) for call in self.git_calls()]
        assert [command for command in commands[first:] if command.startswith("fetch")] == []
        assert [command for command in commands[steady:] if command != "rev-parse HEAD"] == []
        assert Task.objects.filter(ticket=held, phase="coding").count() == 1
        assert parked_question(stalled) is not None
        assert Ticket.objects.get(pk=stalled.pk).state == Ticket.State.TESTED

    def test_a_completion_reads_no_git_ahead_in_a_state_its_phase_does_not_act_in(self) -> None:
        ticket = self._ticket(Ticket.State.NOT_STARTED)
        before = len(self.git_calls())

        for phase, states in PHASE_ACTING_STATES.items():
            for state in set(Ticket.State.values) - states:
                Ticket.objects.filter(pk=ticket.pk).update(state=state)
                ticket.refresh_from_db()
                with ticket.read_git_before_completing(phase):
                    pass

        assert self.git_calls()[before:] == []


def _git_command(call: str) -> str:
    words = call.split()
    while words[:1] in (["-C"], ["-c"]):
        words = words[2:]
    return " ".join(words)


class TestEveryTransitionReadsFirstAndTheOwedRuleHasOneHome:
    def test_each_any_state_walk_has_one_test_per_phase_group(self) -> None:
        walks = Counter(
            name.partition("_in_any_state_")[0]
            for name in vars(TestEveryAdvancingPhaseReadsItsGitBeforeItsWindow)
            if name.endswith(tuple(f"_in_phase_group_{group}" for group in range(WALK_GROUPS)))
        )

        assert sorted(walks.values()) == [WALK_GROUPS] * 3

    def test_ship_and_test_are_called_only_where_their_window_reads_git_first(self) -> None:
        transitions = {"ship", "complete_ship_after_pr_open", "test", "schedule_after_testing"}

        assert _sites(lambda tree: _calls(tree, transitions)) == set(_TRANSITION_CALLERS)
        readers = _sites(
            lambda tree: any(
                _names(tree, reader)
                for reader in ("read_git_before_shipping", "read_git_before_completing", "read_git_before_scheduling")
            )
        )
        assert readers == _READERS

    def test_a_ticket_follows_its_recorded_review_request_only_where_the_window_reads_git_first(self) -> None:
        home = {"core/models/pull_request.py"}

        assert _sites(lambda tree: _calls(tree, {"request_review_when_ready"})) == home
        assert _sites(lambda tree: _names(tree, "read_git_before_requesting_review")) == home

    def test_both_adoption_windows_read_their_git_first(self) -> None:
        assert "preflight=read_git_before_adopting(planned)" in (_SRC / "started_tickets/adoption.py").read_text()
        assert "adoption.read_git_before_adopting(planned)" in (_SRC / "started_tickets/settle.py").read_text()

    def test_the_owed_e2e_rule_is_composed_only_in_its_home(self) -> None:
        composed = _sites(lambda tree: _names(tree, "change_needs_e2e") and _names(tree, "e2e_finding"))

        assert composed == {"core/models/ticket_e2e_route.py"}

    def test_the_walk_sees_a_planted_transition_and_a_planted_rule(self) -> None:
        assert _calls(ast.parse("ticket.ship()"), {"ship"})
        assert not _calls(ast.parse("can_proceed(ticket.ship)"), {"ship"})
        planted = ast.parse("from x import change_needs_e2e, e2e_finding")
        assert _names(planted, "change_needs_e2e")
        assert _names(planted, "e2e_finding")


class TestTheStartedTicketSweepReadsItsGitBeforeTheWriteWindow(_GitForgeWhereGitIsRefusedInTheWriteWindow):
    def test_adopting_a_hand_made_checkout_reads_git_first_and_records_its_row(self) -> None:
        ticket = planned_ticket(Ticket.State.CODED)
        checkout = self.root / "hand-made"
        self.forge._git("worktree", "add", "-q", "-b", "hand-made-branch", str(checkout))
        planned = adoption.AdoptionPlan((Checkout(checkout, "hand-made-branch", CLIENT),))

        notes = run_in_window(
            lambda: adoption.adopt(ticket, planned),
            lambda text: [text],
            "Recording the checkouts of ticket %s failed",
            ticket.pk,
            preflight=adoption.read_git_before_adopting(planned),
        )

        assert notes == [f"adopted {checkout}"], notes
        assert Worktree.objects.filter(ticket=ticket, branch="hand-made-branch").exists()

    def test_a_tested_ticket_whose_open_merge_request_owes_an_e2e_queues_it_with_no_git_in_the_window(self) -> None:
        ticket = self._ticket(Ticket.State.TESTED)
        ticket.merge_extra(set_keys={TESTED_HEAD_KEY: self.head})

        task = phases.schedule(ticket, "e2e")

        assert task is not None
        assert task.phase == "e2e"
        assert self.head[:12] in task.execution_reason
