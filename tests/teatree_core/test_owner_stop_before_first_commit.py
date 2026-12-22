import itertools
import shutil
from pathlib import Path

import pytest
from django.test import TestCase

from teatree.agents.attempt_recorder import AttemptUsage, record_result_envelope
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.models import DeferredQuestion, Session, Task, Ticket, Worktree
from tests._git_forge_fixtures import GitForge

CARDED_STOP = {
    "summary": "Blocked before edits: the forge rejects the stored credential",
    "needs_user_input": True,
    "user_input_reason": "Can you issue a working forge credential for the factory?",
    "user_input_kind": AdminDecision.CREDENTIALS.value,
    "user_input_checked": ["The stored forge credential is rejected on every call."],
    "user_input_card": {
        "why": "Only you can issue a credential the forge accepts.",
        "blocker": "Every push and merge request call fails until the credential works again.",
        "options": [
            {"label": "Issue one", "description": "I start the work with the new credential.", "recommended": True},
            {"label": "Wait", "description": "I leave the work unstarted."},
        ],
    },
}
UNCARDED_STOP = {
    "summary": "Blocked before edits: the fetch failed",
    "needs_user_input": True,
    "user_input_reason": "auth",
}
CLAUDE_ROUTED = AttemptUsage(selected_harness="claude_sdk", route_candidate_index=0, route_source_skill="code")
CLAUDE_UNROUTED = AttemptUsage(selected_harness="claude_sdk")
SECOND_ROUTED = AttemptUsage(selected_harness="second_like", route_candidate_index=0, route_source_skill="code")
_ticket_numbers = itertools.count(1)


class TestAnOwnerStopBeforeTheFirstCommit(TestCase):
    @pytest.fixture(autouse=True)
    def _inject_tmp_path(self, tmp_path: Path) -> None:
        self._tmp_path = tmp_path

    def _claimed(self, phase: str, *, dirty: bool = False) -> Task:
        ticket = Ticket.objects.create(
            overlay="t3-teatree",
            role=Ticket.Role.AUTHOR,
            state=Ticket.State.WORK_STARTED,
            short_description="Restore the factory forge credential",
            issue_url=f"https://example.invalid/work_items/{next(_ticket_numbers)}",
        )
        for index in range(2):
            self._attach_worktree(ticket, index, dirty=dirty and index == 1)
        task = Task.objects.create(
            ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id=phase), phase=phase
        )
        task.claim(claimed_by="loop-slot")
        return task

    def _attach_worktree(self, ticket: Ticket, index: int, *, dirty: bool) -> None:
        forge = GitForge(self._tmp_path / f"repo-{ticket.pk}-{index}")
        forge.commit({"README.md": "seed\n"})
        branch = f"feature-{ticket.pk}"
        forge.checkout(branch, new=True)
        if dirty:
            (forge.root / "README.md").write_text("edited\n", encoding="utf-8")
        Worktree.objects.create(
            ticket=ticket, repo_path=f"org/repo-{index}", branch=branch, extra={"worktree_path": str(forge.root)}
        )

    def _owner_questions(self, task: Task) -> list[DeferredQuestion]:
        return list(
            DeferredQuestion.objects.filter(parked_task=task, audience=DeferredQuestion.Audience.ADMIN_QUESTION)
        )

    def test_a_validated_owner_stop_before_the_first_commit_is_asked_not_refused(self) -> None:
        for phase in ("coding", "debugging"):
            for usage in (CLAUDE_ROUTED, CLAUDE_UNROUTED, SECOND_ROUTED):
                with self.subTest(phase=phase, harness=usage.selected_harness, index=usage.route_candidate_index):
                    task = self._claimed(phase)

                    attempt = record_result_envelope(task, dict(CARDED_STOP), phase=phase, usage=usage)

                    task.refresh_from_db()
                    task.ticket.refresh_from_db()
                    assert (attempt.outcome, task.status) == ("success", Task.Status.COMPLETED), attempt.error
                    assert len(self._owner_questions(task)) == 1
                    assert self._owner_questions(task)[0].evidence["about"] == {
                        "kind": "issue",
                        "title": task.ticket.short_description,
                        "url": task.ticket.issue_url,
                    }
                    assert task.ticket.state == Ticket.State.WORK_STARTED

    def test_a_clean_architecture_stop_records_the_owner_question(self) -> None:
        task = self._claimed("coding")
        result = {
            "summary": "The request leaves the export boundary undecided",
            "needs_user_input": True,
            "user_input_kind": AdminDecision.ARCHITECTURE.value,
            "user_input_reason": "Should the optional export be part of this release?",
            "user_input_checked": ["The request does not define the export boundary."],
            "user_input_card": {
                "why": "The choice determines which data the release exposes.",
                "blocker": "The export boundary needs an owner decision before edits.",
            },
        }

        attempt = record_result_envelope(task, result, phase="coding", usage=SECOND_ROUTED)

        task.refresh_from_db()
        assert (attempt.outcome, task.status) == ("success", Task.Status.COMPLETED), attempt.error
        (question,) = self._owner_questions(task)
        assert question.question == result["user_input_reason"]

    def test_an_owner_stop_with_no_checkout_on_disk_is_asked_not_refused(self) -> None:
        for label in ("no worktree row", "checkout removed from disk"):
            with self.subTest(label):
                task = self._claimed("coding")
                if label == "no worktree row":
                    Worktree.objects.filter(ticket=task.ticket).delete()
                else:
                    for worktree in Worktree.objects.filter(ticket=task.ticket):
                        shutil.rmtree(worktree.worktree_path)

                attempt = record_result_envelope(task, dict(CARDED_STOP), phase="coding", usage=CLAUDE_ROUTED)

                task.refresh_from_db()
                assert (attempt.outcome, task.status) == ("success", Task.Status.COMPLETED), attempt.error
                assert len(self._owner_questions(task)) == 1

    def test_an_owner_stop_with_uncommitted_tracked_changes_is_still_refused(self) -> None:
        for usage in (CLAUDE_ROUTED, CLAUDE_UNROUTED):
            with self.subTest(index=usage.route_candidate_index):
                task = self._claimed("coding", dirty=True)

                attempt = record_result_envelope(
                    task,
                    dict(CARDED_STOP, user_input_kind=AdminDecision.ARCHITECTURE.value),
                    phase="coding",
                    usage=usage,
                )

                task.refresh_from_db()
                assert attempt.error.startswith("landing_unverified:")
                assert (attempt.outcome, attempt.failure_kind) == ("refusal", "landing_unverified")
                assert task.status == Task.Status.FAILED
                assert not self._owner_questions(task)

    def test_a_stop_without_an_owner_card_is_refused_as_before(self) -> None:
        for usage, refusal in (
            (CLAUDE_ROUTED, "landing_unverified: blocked before edits"),
            (CLAUDE_UNROUTED, "landing_unverified: no new commit"),
        ):
            with self.subTest(harness=usage.selected_harness, index=usage.route_candidate_index):
                task = self._claimed("coding")

                attempt = record_result_envelope(task, dict(UNCARDED_STOP), phase="coding", usage=usage)

                task.refresh_from_db()
                assert attempt.error.startswith(refusal)
                assert task.status == Task.Status.FAILED
                assert not self._owner_questions(task)

    def test_a_result_that_names_a_decision_but_does_not_stop_is_not_exempt(self) -> None:
        for needs_user_input in (False, "true"):
            with self.subTest(needs_user_input=needs_user_input):
                task = self._claimed("coding")
                claimed_edit = {"files_modified": [{"path": "a.py", "action": "created"}]}
                result = {**CARDED_STOP, **claimed_edit, "needs_user_input": needs_user_input}

                attempt = record_result_envelope(task, result, phase="coding", usage=CLAUDE_UNROUTED)

                assert attempt.error.startswith("landing_unverified: no new commit")
                assert not self._owner_questions(task)
