"""An e2e blocked outside the factory counts at a gate only as a noted record at every e2e head, stated by e2e-blocked.

It never counts for runtime frontend code or a changed e2e spec: there only the run, or a person's waiver, passes
the gates.
"""

import logging
from collections.abc import Callable
from contextlib import AbstractContextManager
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django_tasks_db.models import DBTaskResult

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.gates.dod_gate import (
    E2E_EVIDENCE_PENDING_KEY,
    DodLocalE2EError,
    check_e2e_before_review,
    check_local_e2e_dod,
    sync_gate_allows,
)
from teatree.core.gates.e2e_mandatory_gate import evaluate_e2e_mandatory
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import PullRequest, Session, Task, Ticket, Worktree
from teatree.core.models.e2e_blocked_outside import BLOCKED_KEY, block_key, blocked_entry_at, record_block
from teatree.core.models.e2e_mandatory_run import E2eMandatoryRun
from tests._git_forge_fixtures import GitForge
from tests._merge_chain_fixtures import planned_ticket
from tests._published_e2e_requests import publish_e2e_checkout, published_e2e_requests

pytestmark = pytest.mark.usefixtures("e2e_scene", published_e2e_requests.__name__)

CLIENT = "example-group/example-client"
ISSUE = f"https://gitlab.com/{CLIENT}/-/work_items/9300"
MR = f"https://gitlab.com/{CLIENT}/-/merge_requests/9301"
PAGE = "apps/web/project.json"
FRONTEND = "libs/feature/src/lib/page.component.html"
SPEC = "e2e/specs/specs/page.spec.ts"
STATEMENT = "teatree.core.evidence.e2e_block_statement"
DETAIL = "no local tenant stack in the slot"
PUBLISH_NOTE = "teatree.core.review.self_review_note.publish_self_review_notes"
ENVELOPE = {
    "summary": "no local tenant stack, so the spec could not run",
    "tests_run": ["t3 teatree run e2e"],
    "tests_passed": [],
    "needs_user_input": False,
}
NOTED = {"cause": "environment", "spec": SPEC, "detail": DETAIL, "noted": "2026-11-23T10:00:00+00:00"}


class Scene:
    def __init__(self, tmp_path: Path) -> None:
        self.forge = GitForge(tmp_path / "checkout")
        self.forge.commit({"README.txt": "base", SPEC: "spec"})
        self.forge.checkout("feature", new=True)
        self.forge.commit({PAGE: "page"})
        self.forge._git("update-ref", "refs/remotes/origin/main", "refs/heads/main")
        self.forge._git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        self.ticket = planned_ticket(Ticket.State.PR_OPENED)
        self.ticket.issue_url = ISSUE
        self.ticket.repos = ["example-client"]
        self.ticket.save()
        self.ticket.merge_extra(set_keys={E2E_EVIDENCE_PENDING_KEY: True})
        self.request = PullRequest.objects.create(
            ticket=self.ticket, overlay="t3-teatree", url=MR, repo=CLIENT, iid="9301"
        )
        publish_e2e_checkout(MR, str(self.forge.root))
        Worktree.objects.create(
            overlay="t3-teatree",
            ticket=self.ticket,
            repo_path="example-client",
            branch="feature",
            extra={"worktree_path": str(self.forge.root)},
        )

    def e2e_attempt(self) -> Task:
        task = Task.objects.create(
            ticket=self.ticket, session=Session.objects.create(ticket=self.ticket, agent_id="e2e"), phase="e2e"
        )
        task.claim(claimed_by="loop-slot")
        record_result_envelope(task, dict(ENVELOPE), phase="e2e")
        task.refresh_from_db()
        return task

    def e2e_blocked(self, publish: MagicMock) -> None:
        with patch(f"{STATEMENT}.publish_text", publish), patch(f"{STATEMENT}.build_publish_host"):
            call_command(
                "ticket",
                "e2e-blocked",
                str(self.ticket.pk),
                *("--head-sha", self.forge.head, "--cause", "environment", "--spec", SPEC, "--detail", DETAIL),
            )

    def stored(self) -> Ticket:
        return Ticket.objects.get(pk=self.ticket.pk)

    def beside_a_checkout_git_cannot_read(self, tmp_path: Path) -> Ticket:
        record_block(self.ticket, self.forge.head, NOTED, request_id=self.request.pk)
        not_a_checkout = tmp_path / "not-a-checkout"
        not_a_checkout.mkdir()
        Worktree.objects.create(
            overlay="t3-teatree",
            ticket=self.ticket,
            repo_path="example-client",
            branch="main",
            extra={"worktree_path": str(not_a_checkout)},
        )
        return self.stored()

    def record_review_request(self) -> None:
        PullRequest.objects.get(ticket=self.ticket).record_review_request(slack_url="https://slack.invalid/p1")

    def queued_self_review_notes(self) -> list[list[object]]:
        return [row.args_kwargs["args"] for row in DBTaskResult.objects.filter(task_path=PUBLISH_NOTE)]

    def ship_gate_refusal(self) -> str:
        return evaluate_e2e_mandatory(self.stored(), read_head=lambda: self.forge.head, read_diff=lambda: [PAGE])


@pytest.mark.django_db
class TestAnE2eBlockedOutsideTheFactory:
    def test_an_attempt_that_executed_no_spec_records_nothing_and_stays_a_retried_error(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)

        task = scene.e2e_attempt()

        attempt = task.attempts.latest("pk")
        assert attempt.failure_kind == FailureKind.RESULT_ERROR
        assert "executed no spec" in attempt.error
        assert BLOCKED_KEY not in scene.stored().extra
        assert scene.stored().state == Ticket.State.PR_OPENED

    def test_e2e_blocked_states_the_block_once_and_requests_the_review(
        self, tmp_path: Path, django_capture_on_commit_callbacks: Callable[..., AbstractContextManager[object]]
    ) -> None:
        scene = Scene(tmp_path)
        scene.e2e_attempt()
        scene.record_review_request()
        publish = MagicMock()

        with django_capture_on_commit_callbacks(execute=True):
            scene.e2e_blocked(publish)
            stated = scene.stored().extra[BLOCKED_KEY]
            scene.e2e_blocked(publish)

        ticket = scene.stored()
        assert ticket.state == Ticket.State.REVIEW_REQUESTED
        assert scene.queued_self_review_notes() == [[ticket.pk]]
        request = ticket.pull_requests.get()
        key = block_key(scene.forge.head, request.pk)
        assert list(stated) == [key]
        assert stated[key]["noted"]
        assert ticket.extra[BLOCKED_KEY] == stated
        assert publish.call_count == 1

    def test_e2e_blocked_queues_the_self_review_note_and_the_review_waits_for_its_recorded_request(
        self, tmp_path: Path, django_capture_on_commit_callbacks: Callable[..., AbstractContextManager[object]]
    ) -> None:
        scene = Scene(tmp_path)

        with django_capture_on_commit_callbacks(execute=True):
            scene.e2e_blocked(MagicMock())

        assert scene.queued_self_review_notes() == [[scene.ticket.pk]]
        assert scene.stored().state == Ticket.State.PR_OPENED

        scene.record_review_request()

        assert scene.stored().state == Ticket.State.REVIEW_REQUESTED

    def test_a_record_without_its_note_is_published_and_noted_by_e2e_blocked(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        unnoted = {"cause": "environment", "spec": SPEC, "detail": DETAIL}
        scene.ticket.merge_extra(merge_into_dicts={BLOCKED_KEY: {scene.forge.head: unnoted}})
        publish = MagicMock()

        scene.e2e_blocked(publish)

        assert publish.call_count == 1
        entry = blocked_entry_at(scene.stored(), scene.forge.head, request_id=scene.request.pk)
        assert entry is not None
        assert entry["noted"]
        assert scene.ship_gate_refusal() == ""

    def test_a_red_run_at_the_head_is_no_block_and_still_holds_the_review(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        E2eMandatoryRun.record(
            ticket=scene.ticket, head_sha=scene.forge.head, spec=SPEC, result="red", posted_url=f"{MR}#note_1"
        )

        with pytest.raises(SystemExit):
            scene.e2e_blocked(MagicMock())

        ticket = scene.stored()
        assert ticket.state == Ticket.State.PR_OPENED
        assert BLOCKED_KEY not in ticket.extra

    def test_a_block_without_the_noted_marker_passes_neither_gate(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        unnoted = {"cause": "environment", "spec": SPEC, "detail": DETAIL}
        record_block(scene.ticket, scene.forge.head, unnoted, request_id=scene.request.pk)

        assert scene.ship_gate_refusal()
        with pytest.raises(DodLocalE2EError):
            check_e2e_before_review(scene.stored())

    def test_a_noted_block_at_one_head_does_not_pass_at_another(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        record_block(scene.ticket, scene.forge.head, NOTED, request_id=scene.request.pk)
        assert scene.ship_gate_refusal() == ""
        check_e2e_before_review(scene.stored())

        scene.forge.commit({PAGE: "page, changed"})

        assert scene.ship_gate_refusal()
        with pytest.raises(DodLocalE2EError):
            check_e2e_before_review(scene.stored())

    def test_a_noted_block_does_not_pass_the_ship_gate_beside_a_checkout_git_cannot_read(self, tmp_path: Path) -> None:
        ticket = Scene(tmp_path).beside_a_checkout_git_cannot_read(tmp_path)

        with pytest.raises(DodLocalE2EError):
            check_local_e2e_dod(ticket)

    def test_the_sync_grants_no_post_ship_state_beside_a_checkout_git_cannot_read(self, tmp_path: Path) -> None:
        ticket = Scene(tmp_path).beside_a_checkout_git_cannot_read(tmp_path)

        assert sync_gate_allows(ticket, Ticket.State.REVIEW_REQUESTED) is False

    def test_the_pass_of_a_noted_block_writes_the_audit_log_line(
        self, tmp_path: Path, caplog: pytest.LogCaptureFixture
    ) -> None:
        scene = Scene(tmp_path)
        record_block(scene.ticket, scene.forge.head, NOTED, request_id=scene.request.pk)

        with caplog.at_level(logging.INFO, logger="teatree.core.gates.dod_gate"):
            check_e2e_before_review(scene.stored())

        passes = [record.getMessage() for record in caplog.records if "gate passed" in record.getMessage()]
        assert any(f"ticket {scene.ticket.pk}" in line and DETAIL in line for line in passes)


class TestE2eBlockedOutsideEndsTheWait:
    @pytest.mark.django_db
    @pytest.mark.parametrize(
        "other_repo", ["https://gitlab.example.test/" + CLIENT, "https://gitlab.com/example/other"]
    )
    def test_a_receipt_from_another_repository_leaves_the_scheduler_block_in_force(
        self, tmp_path: Path, other_repo: str
    ) -> None:
        scene = Scene(tmp_path)
        head = scene.forge.head
        E2eMandatoryRun.record(
            ticket=scene.ticket,
            head_sha=head,
            spec=SPEC,
            result="red",
            posted_url=f"{other_repo}/-/merge_requests/9#note_1",
        )
        assert scene.stored().owed_e2e_head() == head

        record_block(scene.ticket, head, NOTED, request_id=scene.request.pk)

        ticket = scene.stored()
        assert DETAIL in ticket.e2e_blocked_outside()
        assert ticket.owed_e2e_head() == ""
        assert ticket.schedule_e2e_after_ship() is None
        assert not ticket.tasks.filter(phase="e2e").exists()

    @pytest.mark.django_db
    def test_a_ticket_is_blocked_only_when_every_e2e_head_has_its_own_noted_block(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        second = GitForge(tmp_path / "second")
        second.commit({"README.txt": "base"})
        second.checkout("feature-2", new=True)
        second.commit({PAGE: "other page"})
        second._git("update-ref", "refs/remotes/origin/main", "refs/heads/main")
        second._git("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
        request = PullRequest.objects.create(
            ticket=scene.ticket,
            overlay="t3-teatree",
            url=f"https://gitlab.com/{CLIENT}/-/merge_requests/9302",
            repo=CLIENT,
            iid="9302",
        )
        publish_e2e_checkout(request.url, str(second.root), branch="feature-2")
        Worktree.objects.create(
            overlay="t3-teatree",
            ticket=scene.ticket,
            repo_path="example-client",
            branch="feature-2",
            extra={"worktree_path": str(second.root)},
        )

        # Either request alone is insufficient, including when the first checkout is the one still waiting.
        record_block(scene.ticket, second.head, NOTED, request_id=request.pk)
        assert scene.stored().e2e_blocked_outside() == ""

        record_block(scene.ticket, scene.forge.head, NOTED, request_id=scene.request.pk)
        assert scene.stored().e2e_blocked_outside()
        scene.ticket.refresh_from_db()
        scene.ticket.merge_extra(merge_into_dicts={BLOCKED_KEY: {block_key(second.head, request.pk): {}}})
        assert scene.stored().e2e_blocked_outside() == ""

    @pytest.mark.django_db
    def test_a_noted_block_never_stands_in_for_the_run_of_runtime_frontend_code(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.forge.commit({FRONTEND: "page"})
        publish_e2e_checkout(MR, str(scene.forge.root))
        record_block(scene.ticket, scene.forge.head, NOTED, request_id=scene.request.pk)

        refusal = evaluate_e2e_mandatory(
            scene.stored(), read_head=lambda: scene.forge.head, read_diff=lambda: [PAGE, FRONTEND, SPEC]
        )

        assert refusal
        assert scene.stored().e2e_blocked_outside() == ""
        with pytest.raises(DodLocalE2EError):
            check_e2e_before_review(scene.stored())

    @pytest.mark.django_db
    def test_a_noted_block_never_stands_in_for_the_run_of_a_changed_spec(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.forge.commit({SPEC: "spec, changed"})
        publish_e2e_checkout(MR, str(scene.forge.root))
        record_block(scene.ticket, scene.forge.head, NOTED, request_id=scene.request.pk)

        assert scene.stored().e2e_blocked_outside() == ""
        with pytest.raises(DodLocalE2EError):
            check_e2e_before_review(scene.stored())
