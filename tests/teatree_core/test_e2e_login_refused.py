"""An e2e attempt whose test login was refused ends as an environment failure that is never retried or waived."""

from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.gates.dod_gate import E2E_EVIDENCE_PENDING_KEY, DodLocalE2EError, check_e2e_before_review
from teatree.core.gates.e2e_mandatory_gate import evaluate_e2e_mandatory
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import PullRequest, Session, Task, Ticket, Worktree
from teatree.core.models.e2e_blocked_outside import BLOCKED_KEY
from teatree.core.models.e2e_task_target import E2eTaskTarget
from tests._git_forge_fixtures import GitForge
from tests._merge_chain_fixtures import planned_ticket
from tests._published_e2e_requests import serving_e2e_requests

CLIENT = "example-group/example-client"
ISSUE = f"https://gitlab.com/{CLIENT}/-/work_items/9200"
MR = f"https://gitlab.com/{CLIENT}/-/merge_requests/132"
PAGE = "libs/feature/src/lib/page.component.html"
SPEC = "e2e/specs/specs/page.spec.ts"
COMMAND = "teatree.core.evidence.e2e_block_statement"
ENVELOPE = {
    "summary": "the test site refused the test login",
    "tests_run": ["t3 teatree run e2e"],
    "tests_passed": [],
    "needs_user_input": False,
}


class Scene:
    def __init__(self, tmp_path: Path) -> None:
        self.forge = GitForge(tmp_path / "checkout")
        self.forge.commit({"README.txt": "base"})
        self.forge.checkout("feature", new=True)
        self.forge.commit({PAGE: "page", SPEC: "spec"})
        self.forge._git("config", "teatree.targetBranch", "refs/heads/main")
        self.ticket = planned_ticket(Ticket.State.TESTED)
        self.ticket.issue_url = ISSUE
        self.ticket.repos = ["example-client"]
        self.ticket.save()
        PullRequest.objects.create(ticket=self.ticket, overlay="t3-teatree", url=MR, repo=CLIENT, iid="132")
        Worktree.objects.create(
            overlay="t3-teatree",
            ticket=self.ticket,
            repo_path="example-client",
            branch="feature",
            extra={"worktree_path": str(self.forge.root)},
        )
        self.task = Task.objects.create(
            ticket=self.ticket, session=Session.objects.create(ticket=self.ticket, agent_id="e2e"), phase="e2e"
        )
        self.task.claim(claimed_by="loop-slot")

    def record_login_refused(self) -> None:
        with (
            serving_e2e_requests() as requests,
            patch(f"{COMMAND}.publish_text"),
            patch(f"{COMMAND}.build_publish_host"),
        ):
            requests.publish_checkout(MR, str(self.forge.root))
            call_command(
                "ticket",
                "e2e-blocked",
                str(self.ticket.pk),
                "--head-sha",
                self.forge.head,
                "--cause",
                "login",
                "--spec",
                SPEC,
                "--detail",
                "tenanta: the sign-in answered 401",
            )


@pytest.mark.django_db
class TestARefusedTestLogin:
    def test_the_attempt_halts_as_an_environment_failure(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.record_login_refused()

        attempt = record_result_envelope(scene.task, dict(ENVELOPE), phase="e2e")

        scene.task.refresh_from_db()
        assert attempt.failure_kind == FailureKind.TEST_LOGIN_REFUSED
        assert attempt.error.startswith("test_login_refused: test login refused")
        assert scene.task.status == Task.Status.FAILED
        assert not scene.ticket.tasks.filter(phase="e2e", status=Task.Status.PENDING).exists()

    def test_the_refusal_is_no_evidence_for_shipping_or_review(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        scene.record_login_refused()
        scene.ticket.merge_extra(set_keys={E2E_EVIDENCE_PENDING_KEY: True})

        refusal = evaluate_e2e_mandatory(scene.ticket, read_head=lambda: scene.forge.head, read_diff=lambda: [PAGE])

        assert refusal
        with pytest.raises(DodLocalE2EError):
            check_e2e_before_review(Ticket.objects.get(pk=scene.ticket.pk))

    def test_a_request_bound_attempt_preserves_a_legacy_login_stop(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)
        target = E2eTaskTarget(scene.forge.head, scene.ticket.pull_requests.get().pk, scene.ticket.worktrees.get().pk)
        scene.task.execution_reason = target.marker
        scene.task.save(update_fields=["execution_reason"])
        legacy = {"cause": "login", "spec": SPEC, "detail": "sign-in refused", "noted": "then"}
        scene.ticket.merge_extra(merge_into_dicts={BLOCKED_KEY: {target.head: legacy}})

        with serving_e2e_requests() as requests:
            requests.publish_checkout(MR, str(scene.forge.root))
            attempt = record_result_envelope(scene.task, dict(ENVELOPE), phase="e2e")

        assert attempt.failure_kind == FailureKind.TEST_LOGIN_REFUSED

    def test_an_attempt_with_no_spec_and_no_refusal_stays_a_retried_result_error(self, tmp_path: Path) -> None:
        scene = Scene(tmp_path)

        attempt = record_result_envelope(scene.task, dict(ENVELOPE), phase="e2e")

        assert attempt.failure_kind == FailureKind.RESULT_ERROR
