from django.test import TestCase

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.agents.result_envelope_shape import validate_result_keys
from teatree.core.models import AutoReviewDispatch, PullRequest, Session, Task, TaskAttempt, Ticket
from teatree.loop.transient_requeue_correction import corrective_note
from tests._routed_dispatch_kit import admit_route_fallback_loop

SLUG = "souliane/teatree"
PR_ID = 2241
HEAD = "3c7e1a95f0b482d6e13470ac95bd28ef6104a7b9"
PR_URL = f"https://github.com/{SLUG}/pull/{PR_ID}"
ANALYSIS = "Compared the diff and acceptance criteria to the downloaded requirements."
UNEXPECTED = "Agent result contains unexpected keys: "


def review_context(**extra: object) -> dict[str, object]:
    return {"work_item": PR_URL, "documents": ["specs/reviewed-requirements.md"], **extra}


def reviewing_envelope() -> dict[str, object]:
    return {
        "summary": "Independent cold review of the pull request.",
        "review_verdict": {
            "verdict": "merge_safe",
            "reviewed_sha": HEAD,
            "reviewer_identity": "cold-reviewer-agent",
            "gh_verify_result": "green",
            "blast_class": "logic",
            "findings": [],
        },
        "review_context": review_context(analysis=ANALYSIS),
        "anti_vacuity": {
            "ac_coverage": "Every acceptance criterion maps to a test.",
            "proven_tests": ["tests/test_routes.py::test_x"],
            "no_new_tests": False,
        },
    }


class _ReviewingTask(TestCase):
    def setUp(self) -> None:
        admit_route_fallback_loop()
        self.ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.REVIEW_REQUESTED)
        PullRequest.objects.create(ticket=self.ticket, overlay="t3-teatree", url=PR_URL, repo=SLUG, iid=str(PR_ID))
        dispatch = AutoReviewDispatch.enqueue(slug=SLUG, pr_id=PR_ID, head_sha=HEAD, pr_url=PR_URL, overlay="teatree")
        assert dispatch is not None
        self.task: Task = dispatch.task
        self.task.claim(claimed_by="headless-reviewer")

    def record(self, envelope: dict[str, object]) -> TaskAttempt:
        return record_result_envelope(self.task, envelope, phase="reviewing")


class TestAReviewEnvelopeWhoseOnlyDefectIsAnUnknownKey(_ReviewingTask):
    def test_the_baseline_envelope_records_cleanly(self) -> None:
        attempt = self.record(reviewing_envelope())

        assert attempt.error == ""
        assert "dropped_result_keys" not in attempt.result

    def test_the_unknown_key_is_dropped_and_its_name_recorded_once_on_the_attempt(self) -> None:
        attempt = self.record(reviewing_envelope() | {"commentary": "free text", "aside": 1})

        assert attempt.error == ""
        assert attempt.result["dropped_result_keys"] == ["aside", "commentary"]
        assert "commentary" not in attempt.result
        assert "aside" not in attempt.result
        assert attempt.result["review_verdict"]["verdict"] == "merge_safe"
        assert TaskAttempt.objects.filter(task=self.task).count() == 1
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.COMPLETED

    def test_an_analysis_returned_beside_the_review_context_is_filed_inside_it(self) -> None:
        envelope = reviewing_envelope() | {"analysis": ANALYSIS, "review_context": review_context()}

        attempt = self.record(envelope)

        assert attempt.error == ""
        assert attempt.result["review_context"]["analysis"] == ANALYSIS
        assert "analysis" not in attempt.result
        assert "dropped_result_keys" not in attempt.result
        self.task.ticket.refresh_from_db()
        assert self.task.ticket.extra["review_context"]["analysis"] == ANALYSIS

    def test_an_analysis_beside_a_review_context_that_has_its_own_is_dropped_by_name(self) -> None:
        attempt = self.record(reviewing_envelope() | {"analysis": "a second copy"})

        assert attempt.error == ""
        assert attempt.result["review_context"]["analysis"] == ANALYSIS
        assert attempt.result["dropped_result_keys"] == ["analysis"]


class TestAnUnknownKeyNeverLoosensAnotherCheck(_ReviewingTask):
    def test_a_misspelled_required_key_is_still_refused_and_both_names_are_in_the_reason(self) -> None:
        envelope = reviewing_envelope()
        envelope["review_verdicts"] = envelope.pop("review_verdict")

        attempt = self.record(envelope)

        assert "missing required evidence" in attempt.error
        assert f"{UNEXPECTED}review_verdicts" in attempt.error
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.FAILED

    def test_an_unknown_key_beside_another_defect_is_refused_for_that_defect(self) -> None:
        envelope = reviewing_envelope() | {"commentary": "free text"}
        del envelope["review_context"]

        attempt = self.record(envelope)

        assert attempt.error.startswith("review context recording refused: missing review_context")
        assert attempt.result["dropped_result_keys"] == ["commentary"]
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.FAILED
        assert corrective_note(self.task, attempt.error)

    def _refused_by_name(self, name: str, value: object) -> None:
        attempt = self.record(reviewing_envelope() | {name: value})

        assert attempt.error == f"{UNEXPECTED}{name}"
        assert "dropped_result_keys" not in attempt.result
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.FAILED
        assert corrective_note(self.task, attempt.error)

    def test_blocking_findings_returned_beside_a_clean_verdict_are_refused_not_dropped(self) -> None:
        self._refused_by_name("findings", [{"severity": "blocking", "summary": "unchecked input"}])

    def test_a_reviewed_sha_returned_beside_the_verdict_is_refused_not_dropped(self) -> None:
        self._refused_by_name("reviewed_sha", "0" * 40)

    def test_venue_limits_returned_beside_the_verdict_are_refused_not_dropped(self) -> None:
        self._refused_by_name("limits", ["the diff could not be fetched in full"])

    def test_verdict_fields_returned_flat_are_still_refused_by_name_and_still_earn_the_correction(self) -> None:
        envelope = reviewing_envelope()
        flat = envelope.pop("review_verdict")

        attempt = self.record(envelope | flat)

        assert UNEXPECTED in attempt.error
        for name in ("verdict", "reviewed_sha", "findings"):
            assert name in attempt.error
        self.task.refresh_from_db()
        assert self.task.status == Task.Status.FAILED
        assert corrective_note(self.task, attempt.error)


class TestPhasesOutsideTheReviewVerdictSetKeepRefusingUnknownKeys(TestCase):
    PHASES = ("coding", "debugging", "planning", "testing", "shipping", "answering", "critic_reviewing")

    def _claimed(self, phase: str) -> Task:
        ticket = Ticket.objects.create(overlay="t3-teatree", state=Ticket.State.WORK_STARTED)
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)
        task.claim(claimed_by="loop-slot")
        return task

    def test_each_phase_refuses_an_extra_key_whole_and_records_no_drop_note(self) -> None:
        for phase in self.PHASES:
            with self.subTest(phase=phase):
                task = self._claimed(phase)

                attempt = record_result_envelope(task, {"summary": "done", "analysis": "x"}, phase=phase)

                assert attempt.error == f"{UNEXPECTED}analysis"
                assert "dropped_result_keys" not in attempt.result
                task.refresh_from_db()
                assert task.status == Task.Status.FAILED

    def test_the_public_validator_stays_strict_for_every_phase(self) -> None:
        assert validate_result_keys({"summary": "done", "analysis": "x"}) == f"{UNEXPECTED}analysis"
