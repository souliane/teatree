"""``ForgottenMergeDetector`` per-detector tests (BLUEPRINT § 5.7 / plan §8).

The detector answers the same question as the doctor backlog check, and used to answer
it from its own weaker query — ``audits__isnull=True``, no supersede exclusion, no
liveness — at ``severity="error"``. That fired for PRs merged outside the keystone and
for PRs that do not resolve at all. It now reads the canonical population and the shared classifier, so
only a PR the forge reports OPEN is reported.

The forge reader is injected everywhere below. The production default is
:func:`unverified_reader`, so a case that seeded no reader would assert nothing.
"""

import datetime as dt

from django.test import TestCase
from django.utils import timezone

from teatree.core.backend_protocols import PrOpenState
from teatree.core.models import (
    CriticDispatch,
    CriticVerdict,
    DeferredQuestion,
    MergeAudit,
    MergeClear,
    SelfImproveFiring,
    Session,
    Task,
    Ticket,
)
from teatree.core.models.merge_clear import ClearRequest
from teatree.loop.self_improve.actions import run_action_ladder
from teatree.loop.self_improve.detectors import ForgottenMergeDetector
from tests.teatree_core._critic_claims import HARNESS_CRASH_ERROR, NON_HARNESS_ERROR, saturate_merge_claim


def _reads(state: str) -> object:
    def read(pr_url: str) -> str:
        return state

    return read


def _detector(state: str = PrOpenState.OPEN) -> ForgottenMergeDetector:
    return ForgottenMergeDetector(read_state=_reads(state))


def _issue_clear(
    *,
    pr_id: int = 100,
    slug: str = "souliane/teatree",
    reviewed_sha: str = "deadbeef0123456789abcdef0123456789abcdef",
    reviewer_identity: str = "reviewer@example.com",
    blast_class: str = "logic",
) -> MergeClear:
    request = ClearRequest(
        pr_id=pr_id,
        slug=slug,
        reviewed_sha=reviewed_sha,
        reviewer_identity=reviewer_identity,
        gh_verify_result="green",
        blast_class=blast_class,
    )
    return MergeClear.issue(request)


def _stale(pr_id: int, *, hours: float = 1.0) -> MergeClear:
    clear = _issue_clear(pr_id=pr_id)
    MergeClear.objects.filter(pk=clear.pk).update(issued_at=timezone.now() - dt.timedelta(hours=hours))
    return clear


class ForgottenMergeDetectorTests(TestCase):
    def _critic_held_clear(self, pr_id: int) -> tuple[MergeClear, Ticket, CriticVerdict]:
        clear = _stale(pr_id)
        ticket = Ticket.objects.create()
        MergeClear.objects.filter(pk=clear.pk).update(ticket=ticket)
        verdict = CriticVerdict.objects.create(
            ticket=ticket,
            transition="merge",
            head_sha=clear.reviewed_sha,
            grader_identity="critic",
            items=[{"slug": "test_value", "status": "fail", "citation": "test evidence"}],
        )
        return clear, ticket, verdict

    def test_fresh_exact_head_critic_refusal_suppresses_forgotten_merge(self) -> None:
        self._critic_held_clear(206)
        assert _detector().detect() == []

    def test_old_unattended_refusal_and_changed_head_still_report(self) -> None:
        clear, _, verdict = self._critic_held_clear(207)
        CriticVerdict.objects.filter(pk=verdict.pk).update(recorded_at=timezone.now() - dt.timedelta(hours=2))
        assert len(_detector().detect()) == 1

        CriticVerdict.objects.filter(pk=verdict.pk).update(recorded_at=timezone.now())
        MergeClear.objects.filter(pk=clear.pk).update(reviewed_sha="a" * 40)
        assert len(_detector().detect()) == 1

        MergeClear.objects.filter(pk=clear.pk).update(reviewed_sha=verdict.head_sha)
        CriticVerdict.objects.filter(pk=verdict.pk).update(
            items=[
                {"slug": "test_value", "status": "pass", "citation": "tests pass"},
                {"slug": "cleanliness", "status": "pass", "citation": "diff reviewed"},
            ]
        )
        assert len(_detector().detect()) == 1

    def test_active_coding_or_open_owner_question_keeps_old_refusal_held(self) -> None:
        _, ticket, verdict = self._critic_held_clear(208)
        CriticVerdict.objects.filter(pk=verdict.pk).update(recorded_at=timezone.now() - dt.timedelta(hours=2))
        coding = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        assert _detector().detect() == []

        coding.status = Task.Status.FAILED
        coding.save(update_fields=["status"])
        assert len(_detector().detect()) == 1

        question = DeferredQuestion.objects.create(
            question="Approve the held fix?", audience=DeferredQuestion.Audience.ADMIN_QUESTION, parked_task=coding
        )
        assert _detector().detect() == []
        question.answered_at = timezone.now()
        question.save(update_fields=["answered_at"])
        assert len(_detector().detect()) == 1

    def test_pending_debugging_fix_round_keeps_old_refusal_held(self) -> None:
        _, ticket, verdict = self._critic_held_clear(210)
        CriticVerdict.objects.filter(pk=verdict.pk).update(recorded_at=timezone.now() - dt.timedelta(hours=2))
        fix_round = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="debugging")
        assert _detector().detect() == []
        fix_round.status = Task.Status.FAILED
        fix_round.save(update_fields=["status"])
        assert len(_detector().detect()) == 1

    def test_a_non_failed_later_coding_or_debugging_task_keeps_old_refusal_held(self) -> None:
        pr_id = 300
        for phase in ("coding", "debugging"):
            for status in (Task.Status.PENDING, Task.Status.CLAIMED, Task.Status.COMPLETED):
                pr_id += 1
                with self.subTest(phase=phase, status=status):
                    _, ticket, verdict = self._critic_held_clear(pr_id)
                    CriticVerdict.objects.filter(pk=verdict.pk).update(
                        recorded_at=timezone.now() - dt.timedelta(hours=2)
                    )
                    task = Task.objects.create(
                        ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase
                    )
                    Task.objects.filter(pk=task.pk).update(status=status)
                    assert _detector().detect() == []

    def test_a_task_older_than_the_refusal_does_not_hold_it(self) -> None:
        _, ticket, verdict = self._critic_held_clear(320)
        CriticVerdict.objects.filter(pk=verdict.pk).update(recorded_at=timezone.now() - dt.timedelta(hours=2))
        earlier = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="coding")
        Task.objects.filter(pk=earlier.pk).update(created_at=timezone.now() - dt.timedelta(hours=3))
        assert len(_detector().detect()) == 1

    def test_a_non_coding_later_task_does_not_hold_the_refusal(self) -> None:
        _, ticket, verdict = self._critic_held_clear(321)
        CriticVerdict.objects.filter(pk=verdict.pk).update(recorded_at=timezone.now() - dt.timedelta(hours=2))
        Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        assert len(_detector().detect()) == 1

    def test_fires_when_smell_present(self) -> None:
        """CLEAR issued > 30 min ago whose PR is still OPEN ⇒ forgotten merge."""
        _stale(200)
        reports = _detector().detect()
        assert len(reports) == 1
        assert reports[0].severity == "error"
        assert "200" in reports[0].summary

    def test_does_not_fire_when_smell_absent(self) -> None:
        """Recent CLEAR (under 30 min) ⇒ no smell."""
        _issue_clear(pr_id=201)  # issued_at = now
        assert _detector().detect() == []

    def test_does_not_fire_when_merge_audit_exists(self) -> None:
        """A stale CLEAR that was already merged (MergeAudit present) ⇒ no smell."""
        clear = _stale(202, hours=2)
        MergeAudit.objects.create(clear=clear, merged_sha="cafef00d1234", required_checks_status="green")
        assert _detector().detect() == []

    def test_ignores_a_pr_that_already_merged_outside_the_keystone(self) -> None:
        # The 8 live false firings: merged on the forge, so no MergeAudit was ever
        # written. A missing audit is not evidence the merge never happened.
        _stale(4142, hours=187)
        assert _detector(PrOpenState.MERGED).detect() == []

    def test_ignores_a_pr_whose_state_cannot_be_read(self) -> None:
        _stale(4242, hours=187)
        assert _detector(PrOpenState.UNKNOWN).detect() == []

    def test_the_default_reader_can_never_page(self) -> None:
        _stale(4243, hours=187)
        assert ForgottenMergeDetector().detect() == []

    def test_dedup_within_cooldown(self) -> None:
        _stale(203)
        for report in _detector().detect():
            run_action_ladder(report)
        for report in _detector().detect():
            run_action_ladder(report)
        # Same evidence ⇒ one durable row.
        assert SelfImproveFiring.objects.filter(detector="forgotten_merge").count() == 1
        assert SelfImproveFiring.objects.get(detector="forgotten_merge").action_count == 1

    def test_action_ladder_ceiling(self) -> None:
        """Ceiling is ``slack`` per the issue plan."""
        _stale(204)
        reports = _detector().detect()
        assert reports
        assert reports[0].max_rung == SelfImproveFiring.Action.SLACK.value

    def test_auto_fix_false(self) -> None:
        assert ForgottenMergeDetector.auto_fix is False

    def test_payload_carries_pr_identity(self) -> None:
        _stale(205)
        # Detector-specific edge: the payload must carry enough to
        # reconstruct the keystone-merge entry point (pr_id + slug +
        # reviewed_sha) so the user can act on it from the statusline.
        report = _detector().detect()[0]
        assert report.payload["pr_id"] == 205
        assert report.payload["slug"] == "souliane/teatree"
        assert report.payload["reviewed_sha"] == "deadbeef0123456789abcdef0123456789abcdef"


class ForgottenMergeBlockerTests(TestCase):
    """The report says what holds the CLEAR, so nobody reads five tables to find out."""

    def _stalled(self, pr_id: int) -> tuple[MergeClear, Ticket]:
        clear = _stale(pr_id)
        ticket = Ticket.objects.create()
        MergeClear.objects.filter(pk=clear.pk).update(ticket=ticket)
        return clear, ticket

    def _record_old_verdict(self, ticket: Ticket, clear: MergeClear, status: str) -> None:
        verdict = CriticVerdict.objects.create(
            ticket=ticket,
            transition="merge",
            head_sha=clear.reviewed_sha,
            grader_identity="critic",
            items=[{"slug": slug, "status": status, "citation": "evidence"} for slug in ("test_value", "cleanliness")],
        )
        CriticVerdict.objects.filter(pk=verdict.pk).update(recorded_at=timezone.now() - dt.timedelta(hours=2))

    def _blocker(self, pr_id: int) -> str:
        (report,) = _detector().detect()
        assert report.payload["pr_id"] == pr_id
        assert report.payload["blocker"] in report.summary
        return report.payload["blocker"]

    def test_a_clear_without_a_ticket_names_that(self) -> None:
        _stale(240)
        assert self._blocker(240) == "no_ticket"

    def test_a_head_no_critic_was_armed_for_names_that(self) -> None:
        self._stalled(241)
        assert self._blocker(241) == "no_critic_dispatched"

    def test_a_live_critic_names_that(self) -> None:
        clear, ticket = self._stalled(242)
        CriticDispatch.enqueue(ticket=ticket, transition="merge", head_sha=clear.reviewed_sha, contract="grade")
        assert self._blocker(242) == "critic_live"

    def test_a_saturated_critic_names_the_kind_that_spent_its_budget(self) -> None:
        clear, ticket = self._stalled(243)
        saturate_merge_claim(ticket, clear.reviewed_sha)
        assert self._blocker(243) == "critic_saturated:harness_crash"

    def test_a_critic_that_spent_its_budget_inside_the_pause_names_the_kind_too(self) -> None:
        clear, ticket = self._stalled(248)
        saturate_merge_claim(ticket, clear.reviewed_sha, deadline_in=dt.timedelta(minutes=30))
        assert self._blocker(248) == "critic_saturated:harness_crash"

    def test_a_spent_budget_outranks_a_reopened_critic_still_running_past_its_deadline(self) -> None:
        clear, ticket = self._stalled(249)
        claim = saturate_merge_claim(ticket, clear.reviewed_sha)
        Task.objects.filter(pk=claim.task_id).update(status=Task.Status.PENDING)
        assert self._blocker(249) == "critic_saturated:harness_crash"

    def test_a_saturated_critic_names_the_kind_of_its_latest_attempt(self) -> None:
        clear, ticket = self._stalled(250)
        saturate_merge_claim(ticket, clear.reviewed_sha, errors=(NON_HARNESS_ERROR, HARNESS_CRASH_ERROR))
        assert self._blocker(250) == "critic_saturated:harness_crash"

    def test_a_saturated_critic_that_judged_names_a_different_kind(self) -> None:
        clear, ticket = self._stalled(244)
        saturate_merge_claim(ticket, clear.reviewed_sha, errors=(NON_HARNESS_ERROR,) * 3)
        assert self._blocker(244) == "critic_saturated:no_result_envelope"

    def test_a_failed_verdict_names_the_unmet_items(self) -> None:
        clear, ticket = self._stalled(245)
        self._record_old_verdict(ticket, clear, status="fail")
        assert self._blocker(245) == "verdict_unmet:test_value,cleanliness"

    def test_a_clean_verdict_leaves_no_critic_blocker(self) -> None:
        clear, ticket = self._stalled(246)
        self._record_old_verdict(ticket, clear, status="pass")
        assert self._blocker(246) == "none_found"

    def test_the_blocker_never_changes_the_firing_identity(self) -> None:
        clear, ticket = self._stalled(247)
        (before,) = _detector().detect()
        saturate_merge_claim(ticket, clear.reviewed_sha)
        (after,) = _detector().detect()

        assert after.payload["blocker"] != before.payload["blocker"]
        assert (after.dedup_key, after.state_hash) == (before.dedup_key, before.state_hash)
