"""One ticket is run through its life and no step may redo work the factory already holds.

Each scenario is one rework mechanism driven through the real entry point that decides it, and is a strict expected
failure until the fix named in its marker lands; that fix deletes its own marker. ``Life.step`` reads the five
invariants after every step, so a scenario also fails when a step breaks one the scenario does not name.
"""

import ast
import re
from pathlib import Path
from unittest.mock import patch

import pytest
from django_tasks_db.models import DBTaskResult

from teatree.agents.attempt_recorder import AttemptUsage, record_result_envelope
from teatree.agents.interrupted_work import keep_interrupted_work
from teatree.core.factory.phase_task_mint import create_phase_task
from teatree.core.managers_task_claim import drain_block_reason
from teatree.core.models import ReviewVerdict, Task, TaskAttempt, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.errors import TaskMintRefusedError
from teatree.core.models.red_mr_fix_attempt import RedMrFixAttempt
from teatree.core.models.self_review import SelfReview
from teatree.core.models.task_enqueue import enqueue_phase_task
from teatree.loop.dispatch import dispatch as dispatch_signals
from teatree.loop.drain import DrainPacing, drain_worker
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.scanners.base import ScanSignal
from teatree.loop.scanners.pr_sweep import PrSummary
from teatree.loop.scanners.pr_sweep_branch_update import (
    BRANCH_UPDATED_DECISION,
    RemedyContext,
    TickBudget,
    remedy_stale_base,
)
from teatree.loop.scanners.pr_sweep_gitlab import GlabPrApiClient
from teatree.started_tickets import asks, ladder
from tests._lifecycle_kit import (
    Life,
    a_full_pool,
    cancelled_ticket,
    claimed_coding_task,
    drive_turns,
    given,
    really_pushing,
    remote_trees,
    rows_naming,
    tree_of,
)
from tests._stranded_fixtures import PUSH_JOB_SUFFIX, Slot, record_checkout, run_worker, stand_no_worker_up
from tests.teatree_agent_sandbox.test_agent_sandbox_dispatch import _task
from tests.teatree_agents.test_in_session_refusal_feedback import _claimed_task, _turn
from tests.teatree_started_tickets.test_started_tickets import _past_deadline, _pending, _started, sweep
from tests.teatree_started_tickets.test_started_tickets_interrupted_push import _killed_run

pytestmark = pytest.mark.django_db

GITLAB_SLUG = "example-group/tooling/example-factory"
OLD_HEAD, NEW_HEAD = "a" * 40, "b" * 40
BOT = "factory-bot"
WORK_DONE = {"summary": "done", "files_modified": ["work.txt"], "commands_executed": ["git commit"]}


@pytest.fixture
def life() -> Life:
    with Life() as life:
        yield life


class TestTicketLifecycleNoRework:
    def test_mechanism_01_a_merge_of_main_keeps_every_verdict_on_a_gitlab_head(self, life: Life) -> None:
        ReviewVerdict.record(
            pr_id=7, slug=GITLAB_SLUG, reviewed_sha=OLD_HEAD, verdict="merge_safe", reviewer_identity="cold-reviewer"
        )

        with life.step():
            carried = life.move_head(slug=GITLAB_SLUG, pr_id=7, old=OLD_HEAD, new=NEW_HEAD, host_kind="gitlab")

        assert carried

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason="mechanism 2: a finished task with the same input is not a duplicate for the mint; closed by fix B",
    )
    def test_mechanism_02_a_second_mint_with_equal_input_and_a_result_creates_no_row(self, life: Life) -> None:
        ticket = _started(2002, state=Ticket.State.PLAN_RECORDED)
        with life.step():
            first = create_phase_task(ticket, phase="debugging", agent_id="sim", reason="investigate")
        life.finish(first)

        with life.step():
            again = create_phase_task(ticket, phase="debugging", agent_id="sim", reason="investigate")

        assert again.pk == first.pk

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason="mechanism 3: a refusal the agent could fix fails the task instead of a correction turn; "
        "closed by fix C",
    )
    def test_mechanism_03_a_refused_review_envelope_gets_a_correction_turn(self) -> None:
        task = _claimed_task("reviewing", Ticket.State.TESTED)
        refused = '{"summary": "stale checkout", "review_head_mismatch": {"reason": "stale"}}'

        _outcome, session = drive_turns(
            task, _turn(refused), _turn('{"summary": "ok", "commands_executed": ["x"]}'), phase="reviewing"
        )

        assert len(session.prompts) == 2

    def test_mechanism_04_a_full_pool_leaves_the_task_pending_with_no_attempt(
        self, life: Life, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        with a_full_pool(monkeypatch, tmp_path):
            task = _task("coding", tmp_path)
            life.unseated.add(task.pk)
            with life.step():
                claimed = Task.objects.claim_next_pending(claimed_by="loop")

        assert claimed is None
        assert not TaskAttempt.objects.filter(task=task).exists()

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason="mechanism 5: work an ended attempt left uncommitted stays in the checkout only; closed by fix E",
    )
    def test_mechanism_05_a_killed_run_with_a_dirty_tree_leaves_the_remote_holding_the_tree(
        self, life: Life, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        life.slot = Slot.build(tmp_path)
        stand_no_worker_up(tmp_path, monkeypatch)
        ticket = _started(2005, state=Ticket.State.PLAN_RECORDED)
        record_checkout(ticket, life.slot)
        task = _killed_run(ticket)
        (life.slot.path / "work.txt").write_text("edited after the last commit\n")
        (life.slot.path / "scratch.txt").write_text("never added\n")
        life.end_attempt()
        given(
            "the dirty tree is already on the remote",
            holds=tree_of(life.slot.path) not in remote_trees(life.slot.origin),
        )

        with life.step(), really_pushing(life.slot):
            keep_interrupted_work(task, after_attempt=0)
            DBTaskResult.objects.exclude(task_path__endswith=PUSH_JOB_SUFFIX).delete()
            run_worker()

        assert tree_of(life.slot.path) in remote_trees(life.slot.origin)

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason="mechanism 6: a drain checkpoints every run in flight; closed by fix G",
    )
    def test_mechanism_06_a_drain_with_a_claimed_task_interrupts_no_attempt(self, life: Life) -> None:
        ticket = _started(2006, state=Ticket.State.PLAN_RECORDED)
        task = Task.objects.create(ticket=ticket, session=ticket.resolve_phase_session(agent_id="sim"), phase="coding")
        task.claim(claimed_by="loop-slot")

        with life.step():
            pacing = DrainPacing(poll_interval=1, sleep=life.clock.advance, monotonic=life.clock)
            drain_worker(timeout=1, pacing=pacing)

        assert drain_block_reason() == ""

    def test_mechanism_07_a_cancel_that_says_stop_mints_nothing(self, life: Life) -> None:
        ticket = cancelled_ticket(2007, reason="stop")

        with life.step():
            sweep()
            for ask in DeferredQuestion.pending().filter(dedupe_marker__startswith=f"factory-ask:{ticket.pk}:cancel:"):
                _past_deadline(ask)
            sweep()

        assert _pending(ticket) == []

    def test_mechanism_09_create_past_the_phase_is_refused_with_the_reason(self, life: Life) -> None:
        ticket = _started(2009, state=Ticket.State.PR_OPENED)

        with life.step():
            try:
                enqueue_phase_task(ticket=ticket, phase="coding", reason="do it again")
            except TaskMintRefusedError as exc:
                refusal = str(exc)
            else:
                refusal = ""

        assert "past the coding phase" in refusal

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason="mechanism 11: GitLab has no deterministic branch update so a model run merges main; closed by fix G",
    )
    def test_mechanism_11_a_clean_merge_of_main_on_a_gitlab_mr_uses_no_model_attempt(self) -> None:
        pr = PrSummary(
            slug=GITLAB_SLUG,
            number=11,
            head_sha=NEW_HEAD,
            is_draft=False,
            has_changes_requested=False,
            url=f"https://gitlab.com/{GITLAB_SLUG}/-/merge_requests/11",
            title="MR 11",
            behind_main=True,
            author=BOT,
            same_repo=True,
        )
        context = RemedyContext(
            api=GlabPrApiClient(), flag=lambda *_, **__: None, self_identities=(BOT,), overlay="t3-teatree"
        )

        attempt = remedy_stale_base(pr, ctx=context, budget=TickBudget())

        assert attempt.decision == BRANCH_UPDATED_DECISION
        assert not Task.objects.exists()

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason="mechanism 12: a success with an unpushed commit mints the next phase first; closed by fix 1 with fix D",
    )
    def test_mechanism_12_a_success_with_an_unpushed_commit_reaches_the_remote_before_the_next_mint(
        self, life: Life, tmp_path: Path
    ) -> None:
        life.slot = Slot.build(tmp_path)
        task = claimed_coding_task(life, _started(2012, state=Ticket.State.PLAN_RECORDED))
        life.end_attempt()
        given("the commit is already on the remote", holds=life.slot.origin_head != life.slot.local_head)

        with life.step(), really_pushing(life.slot):
            record_result_envelope(task, WORK_DONE, phase="coding", usage=AttemptUsage(tool_calls=3))

        assert life.slot.origin_head == life.slot.local_head

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason="mechanism 15: a refused commit leaves the tree in the checkout and fails the task; closed by fix E with fix C",
    )
    def test_mechanism_15_a_commit_hook_that_failed_leaves_the_tree_on_the_ref_and_the_task_going(
        self, life: Life, tmp_path: Path
    ) -> None:
        life.slot = Slot.build(tmp_path)
        task = claimed_coding_task(life, _started(2015, state=Ticket.State.PLAN_RECORDED))
        (life.slot.path / "work.txt").write_text("the formatter's edit, never committed\n")
        life.end_attempt()
        given(
            "the dirty tree is already on the remote",
            holds=tree_of(life.slot.path) not in remote_trees(life.slot.origin),
        )

        with life.step(), really_pushing(life.slot):
            record_result_envelope(task, WORK_DONE, phase="coding", usage=AttemptUsage(tool_calls=3))

        task.refresh_from_db()
        assert task.status != Task.Status.FAILED
        assert tree_of(life.slot.path) in remote_trees(life.slot.origin)

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason="mechanism 8: an answer on an unchanged plan and base plans the ticket again; closed by fix B",
    )
    def test_mechanism_08_an_answer_on_an_unchanged_plan_and_base_mints_no_planning_task(self, life: Life) -> None:
        ticket = _started(2008, state=Ticket.State.CODED)
        question = asks.record_ask(
            ticket,
            asks.AskKind.HALT,
            anchor_pk=0,
            problem="the tests failed",
            now=ticket.transitions.latest("pk").created_at,
        )
        answer = "rework: split the migration"
        question.apply_answer(answer, resolved_via=DeferredQuestion.ResolvedVia.LOCAL)
        question.refresh_from_db()

        with life.step():
            ladder.apply_answer(ticket, answer, phase="testing", source=question)

        assert "planning" not in [task.phase for task in _pending(ticket)]

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason="mechanism 10: the same review on one head is minted again after its verdict; closed by fix B and fix A",
    )
    def test_mechanism_10_the_same_review_on_one_head_twice_leaves_one_verdict(self, life: Life) -> None:
        ticket = _started(2010, state=Ticket.State.TESTED)
        with life.step():
            first = create_phase_task(ticket, phase="reviewing", agent_id="sim", reason="review the head")
        verdict = {"verdict": "merge_safe", "reviewed_sha": OLD_HEAD}
        life.finish(first, review_verdict=verdict)
        ReviewVerdict.record(
            pr_id=10, slug=GITLAB_SLUG, reviewed_sha=OLD_HEAD, verdict="merge_safe", reviewer_identity="cold-reviewer"
        )

        with life.step():
            again = create_phase_task(ticket, phase="reviewing", agent_id="sim", reason="review the head")

        assert again.pk == first.pk
        assert ReviewVerdict.objects.filter(slug=GITLAB_SLUG, pr_id=10, reviewed_sha=OLD_HEAD).count() == 1

    @pytest.mark.xfail(
        strict=True,
        raises=AssertionError,
        reason="mechanism 13: a hold with no blocking finding is reworked as a coding round; closed by fix 2",
    )
    def test_mechanism_13_a_hold_with_no_blocking_finding_mints_no_coding_round(self, life: Life) -> None:
        ticket = _started(2013, state=Ticket.State.TESTED)
        review = Task.objects.create(
            ticket=ticket, session=ticket.resolve_phase_session(agent_id="sim"), phase="reviewing"
        )
        life.finish(review, review_verdict={"verdict": "hold", "reviewed_sha": OLD_HEAD, "findings": []})

        with life.step():
            ticket.requeue_self_review_rework(SelfReview.held_for_rework(ticket))

        assert not ticket.tasks.filter(phase="coding", status__in=Task.Status.active()).exists()

    def test_mechanism_14_an_overlap_refusal_leaves_a_row_with_the_reason(self, life: Life) -> None:
        url = f"https://gitlab.com/{GITLAB_SLUG}/-/merge_requests/14"
        ticket = _started(2014, state=Ticket.State.PLAN_RECORDED)
        Ticket.objects.filter(pk=ticket.pk).update(issue_url=url)
        reason = "wait for the older merge request 9"
        signal = ScanSignal(
            kind="my_pr.failed",
            summary=f"PR needs a fix: {url}",
            payload={
                "pr_url": url,
                "head_sha": OLD_HEAD,
                "fix_kind": RedMrFixAttempt.Kind.CI_RED,
                "overlay": "t3-teatree",
            },
        )

        with (
            life.step(),
            patch("teatree.loop.fix_dispatch._live_head", return_value=OLD_HEAD),
            patch("teatree.loop.own_mr_fix_rounds.overlap_refusal", return_value=reason) as refusal,
        ):
            persist_agent_actions([action for action in dispatch_signals([signal]) if action.kind == "agent"])

        given("the handler never read the overlap", holds=refusal.call_count == 1)
        assert rows_naming(reason)


MECHANISM = re.compile(r"^test_mechanism_(\d{2})_")
MARKED = re.compile(r"^mechanism (\d+): ")


def _scenarios() -> list[ast.FunctionDef]:
    tree = ast.parse(Path(__file__).read_text(encoding="utf-8"))
    return [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name.startswith("test_mechanism")]


def _marker_reasons(scenario: ast.FunctionDef) -> list[str]:
    return [
        keyword.value.value
        for decorator in scenario.decorator_list
        if isinstance(decorator, ast.Call)
        for keyword in decorator.keywords
        if keyword.arg == "reason" and isinstance(keyword.value, ast.Constant)
    ]


class TestEveryScenarioNamesItsMechanism:
    def test_the_name_carries_a_mechanism_number_from_1_to_15_that_no_other_scenario_has(self) -> None:
        numbers = [int(match.group(1)) for node in _scenarios() if (match := MECHANISM.match(node.name))]

        assert len(numbers) == len(_scenarios())
        assert all(1 <= number <= 15 for number in numbers)
        assert len(set(numbers)) == len(numbers)

    def test_a_marker_still_on_a_scenario_names_the_same_mechanism_and_the_fix_that_closes_it(self) -> None:
        for scenario in _scenarios():
            number = MECHANISM.match(scenario.name)
            for reason in _marker_reasons(scenario):
                named = MARKED.match(reason)
                assert number is not None
                assert named is not None
                assert int(named.group(1)) == int(number.group(1)), scenario.name
                assert "; closed by fix " in reason, scenario.name
