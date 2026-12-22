import io

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.core.models import Session, Task, TaskAttempt, Ticket
from tests._decision_model_kit import DecisionModelStub, choosing, recorded_rows
from tests._owner_aliases import register_owner_aliases

pytestmark = pytest.mark.filterwarnings(
    "ignore:In Typer, only the parameter 'autocompletion' is supported.*:DeprecationWarning",
)


class TestTasksCompleteEvidenceGate(TestCase):
    """Fail-closed artifact-evidence gate on ``tasks complete --note``.

    A completion note that ASSERTS an external outcome (merged / posted /
    shipped / deployed) must carry a resolvable artifact pointer, or the
    completion is refused. A note with no outcome claim — the common internal
    path — is never gated.
    """

    def _claimed_task(self) -> Task:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.WORK_STARTED)
        session = Session.objects.create(ticket=ticket, overlay="test")
        task = Task.objects.create(
            ticket=ticket,
            session=session,
            phase="coding",
        )
        task.claim(claimed_by="worker-1")
        return task

    def _failed_task(self) -> Task:
        ticket = Ticket.objects.create(overlay="test", state=Ticket.State.WORK_STARTED)
        session = Session.objects.create(ticket=ticket, overlay="test")
        return Task.objects.create(
            ticket=ticket,
            session=session,
            phase="coding",
            status=Task.Status.FAILED,
        )

    def test_outcome_claim_without_pointer_refused_fail_closed(self) -> None:
        task = self._claimed_task()
        stderr = io.StringIO()

        with pytest.raises(SystemExit) as exc:
            call_command("tasks", "complete", task.pk, note="shipped to prod", stderr=stderr)

        assert exc.value.code == 1
        assert "no resolvable artifact pointer" in stderr.getvalue()
        # Fail-closed: the task is NOT completed and no attempt was recorded.
        task.refresh_from_db()
        assert task.status == Task.Status.CLAIMED
        assert not TaskAttempt.objects.filter(task=task).exists()

    def test_spoofed_pointer_is_refused_fail_closed(self) -> None:
        # A note that asserts an outcome but whose "pointer" is vacuous
        # (a bare word/word token, a dictionary-word hex run) is refused —
        # the assertion holds, the evidence does not.
        task = self._claimed_task()

        with pytest.raises(SystemExit) as exc:
            call_command("tasks", "complete", task.pk, note="merged the deadbeef branch")

        assert exc.value.code == 1
        task.refresh_from_db()
        assert task.status == Task.Status.CLAIMED
        assert not TaskAttempt.objects.filter(task=task).exists()

    def test_outcome_claim_with_pointer_succeeds_and_records_evidence(self) -> None:
        task = self._claimed_task()

        call_command("tasks", "complete", task.pk, note="shipped via https://example.com/mr/77")

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        attempt = TaskAttempt.objects.filter(task=task).first()
        assert attempt is not None
        assert attempt.result == {"complete_note": "shipped via https://example.com/mr/77"}

    def test_internal_completion_without_outcome_claim_still_succeeds(self) -> None:
        # Regression guard (load-bearing, non-breaking): an internal-progress
        # note with no outcome verb is never gated.
        task = self._claimed_task()

        call_command("tasks", "complete", task.pk, note="refactored the parser and split the module")

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        attempt = TaskAttempt.objects.filter(task=task).first()
        assert attempt is not None
        assert attempt.result == {"complete_note": "refactored the parser and split the module"}

    def test_internal_note_containing_outcome_verb_still_succeeds(self) -> None:
        # Regression guard: a note that merely CONTAINS an outcome verb while
        # describing internal code work asserts no external outcome — it must
        # complete ungated even though "merged" appears in it.
        task = self._claimed_task()

        call_command("tasks", "complete", task.pk, note="merged the two helper functions into one")

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        attempt = TaskAttempt.objects.filter(task=task).first()
        assert attempt is not None
        assert attempt.result == {"complete_note": "merged the two helper functions into one"}

    def test_completion_with_no_note_still_succeeds(self) -> None:
        # The plainest internal path: no note at all is never gated.
        task = self._claimed_task()

        call_command("tasks", "complete", task.pk)

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert not TaskAttempt.objects.filter(task=task).exists()

    def test_failed_task_completes_with_valid_note(self) -> None:
        # A failed, unclaimed task whose work landed out-of-band is
        # resolved through the CLI by `complete --note "<artifact-pointer>"`.
        # The transition is failed -> completed; the evidence gate vets
        # the note, then the task is marked completed and the note recorded.
        task = self._failed_task()

        call_command("tasks", "complete", task.pk, note="merged via https://example.com/pr/49")

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        attempt = TaskAttempt.objects.filter(task=task).first()
        assert attempt is not None
        assert attempt.result == {"complete_note": "merged via https://example.com/pr/49"}

    def test_failed_task_rejected_without_note(self) -> None:
        # Completing a failed task out-of-band demands evidence — a
        # missing or blank --note is refused and the task stays failed.
        task = self._failed_task()
        stderr = io.StringIO()

        with pytest.raises(SystemExit) as exc:
            call_command("tasks", "complete", task.pk, stderr=stderr)

        assert exc.value.code == 1
        assert "--note" in stderr.getvalue()
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert not TaskAttempt.objects.filter(task=task).exists()

    def test_failed_task_rejected_with_blank_note(self) -> None:
        # A whitespace-only --note carries no evidence and is refused.
        task = self._failed_task()
        stderr = io.StringIO()

        with pytest.raises(SystemExit) as exc:
            call_command("tasks", "complete", task.pk, note="   ", stderr=stderr)

        assert exc.value.code == 1
        assert "--note" in stderr.getvalue()
        task.refresh_from_db()
        assert task.status == Task.Status.FAILED
        assert not TaskAttempt.objects.filter(task=task).exists()

    def test_claimed_task_completion_unchanged_by_failed_path(self) -> None:
        # Regression: the existing claimed -> completed path keeps
        # working with no note required (note remains whatever it is today).
        task = self._claimed_task()

        call_command("tasks", "complete", task.pk)

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        assert not TaskAttempt.objects.filter(task=task).exists()

    def test_answerer_slack_ts_completion_succeeds_and_stores_permalink(self) -> None:
        # An answerer records its post as a Slack channel:ts; the gate accepts it
        # and the stored note carries the normalized archives permalink rather
        # than the raw ts (no hand-built permalink workaround needed).
        task = self._claimed_task()

        call_command("tasks", "complete", task.pk, note="posted slack:C0DEMOCHAN1:1717603200.123456")

        task.refresh_from_db()
        assert task.status == Task.Status.COMPLETED
        attempt = TaskAttempt.objects.filter(task=task).first()
        assert attempt is not None
        assert attempt.result == {
            "complete_note": "posted https://slack.com/archives/C0DEMOCHAN1/p1717603200123456",
        }


class TestTheDecisionModelReadsACompletionNoteBesideTheGate(TestCase):
    def test_a_note_on_his_own_work_is_read_refused_or_not_and_a_note_on_another_repositorys_never_is(self) -> None:
        register_owner_aliases("acme")
        refused, internal = "shipped to prod", "refactored the parser and split the module"
        for namespace, read in (("company", []), ("acme", [refused, internal])):
            ticket = Ticket.objects.create(
                overlay="test",
                state=Ticket.State.WORK_STARTED,
                issue_url=f"https://forge.example.invalid/{namespace}/app/-/issues/9",
            )
            task = Task.objects.create(
                ticket=ticket, session=Session.objects.create(ticket=ticket, overlay="test"), phase="coding"
            )
            task.claim(claimed_by="worker-1")
            with self.subTest(namespace), DecisionModelStub(choosing("1", {"1": 0.9})).serving("assess") as model:
                with pytest.raises(SystemExit):
                    call_command("tasks", "complete", task.pk, note=refused, stderr=io.StringIO())
                call_command("tasks", "complete", task.pk, note=internal)

            assert [body["state"] for body in model.bodies] == [f"A note about to be posted:\n{note}" for note in read]
        assert [(row["kind"], row["llm_choice"]) for row in recorded_rows()] == [
            ("completion_claim", 1),
            ("completion_claim", 2),
        ]
