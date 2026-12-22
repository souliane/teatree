"""An author's self-review verdict is read back from the attempt its reviewing task recorded."""

from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone

from teatree.core.models import Session, Task, TaskAttempt, Ticket
from teatree.core.models.review_verdict import Finding
from teatree.core.models.self_review import HeldFinding, SelfReview
from tests.teatree_core._self_review_helpers import (
    FAILURE_SCENARIO,
    HELD_SHA,
    LONG_SUMMARY,
    author_ticket,
    completed_self_review,
    head,
    self_review_result,
)


def _attempt(task: Task, result: dict[str, object], *, error: str = "") -> None:
    TaskAttempt.objects.create(task=task, ended_at=timezone.now(), exit_code=0, error=error, result=result)


class TestLatestFor(TestCase):
    def test_the_newest_recorded_verdict_wins(self) -> None:
        ticket = author_ticket()
        completed_self_review(ticket, "hold")
        cleared = completed_self_review(ticket, "merge_safe")

        latest = SelfReview.latest_for(ticket)

        assert latest is not None
        assert (latest.task_pk, latest.is_hold) == (cleared.pk, False)
        assert SelfReview.open_hold_for(ticket) is None

    def test_a_saved_full_review_head_must_prefix_the_checkout_head(self) -> None:
        ticket = author_ticket()
        completed_self_review(ticket, "merge_safe", reviewed_sha=HELD_SHA)
        review = SelfReview.latest_for(ticket)

        assert review is not None
        assert review.judged(HELD_SHA)
        assert not review.judged(HELD_SHA[:10])

    def test_a_failed_task_and_a_refused_attempt_are_not_a_self_review(self) -> None:
        ticket = author_ticket()
        held = completed_self_review(ticket, "hold")
        session = Session.objects.create(ticket=ticket, agent_id="review")
        failed = Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.FAILED)
        _attempt(failed, self_review_result("merge_safe"))
        refused = completed_self_review(ticket, "merge_safe")
        refused.attempts.update(error="anti-vacuity recording refused: missing anti_vacuity")

        latest = SelfReview.latest_for(ticket)

        assert latest is not None
        assert latest.task_pk == held.pk
        assert latest.reviewed_sha == HELD_SHA

    def test_a_refused_merge_safe_attempt_on_the_held_task_does_not_clear_it(self) -> None:
        ticket = author_ticket()
        held = completed_self_review(ticket, "hold")
        _attempt(held, self_review_result("merge_safe"), error="anti-vacuity recording refused: missing anti_vacuity")

        review = SelfReview.of_task(held)

        assert review is not None
        assert review.is_hold

    def test_a_review_reads_its_completed_rework_history_once(self) -> None:
        ticket = author_ticket()
        original = completed_self_review(ticket, "hold")
        Task.objects.create(
            ticket=ticket,
            session=original.session,
            parent_task=original,
            phase="coding",
            status=Task.Status.COMPLETED,
        )
        latest = completed_self_review(ticket, "merge_safe")

        with CaptureQueriesContext(connection) as queries:
            review = SelfReview.of_task(latest)

        assert review is not None
        assert review.task_pk == latest.pk
        attempt_source = f'FROM "{TaskAttempt._meta.db_table}"'
        history_reads = [
            query["sql"] for query in queries if attempt_source in query["sql"] and "'review_verdict'" in query["sql"]
        ]
        assert len(history_reads) == 3

    def test_a_later_verdictless_attempt_hides_the_hold_from_neither_reader(self) -> None:
        ticket = author_ticket()
        held = completed_self_review(ticket, "hold")
        _attempt(held, {"summary": "closed out of band"})

        assert SelfReview.of_task(held) == SelfReview.latest_for(ticket)
        assert SelfReview.open_hold_for(ticket) is not None

    def test_a_hold_parked_for_user_input_is_not_a_verdict(self) -> None:
        ticket = author_ticket()
        parked = completed_self_review(ticket, "hold")
        parked.attempts.update(result={**self_review_result("hold"), "needs_user_input": True})

        assert SelfReview.of_task(parked) is None
        assert SelfReview.latest_for(ticket) is None

    def test_the_verdict_is_normalised(self) -> None:
        ticket = author_ticket()
        completed_self_review(ticket, " HOLD ")

        assert SelfReview.open_hold_for(ticket) is not None

    def test_unverified_self_review_does_not_pass_and_asks_for_no_rework(self) -> None:
        ticket = author_ticket()
        completed_self_review(ticket, "unverified")

        review = SelfReview.latest_for(ticket)

        assert review is not None
        assert (review.is_hold, review.passed) == (True, False)
        assert SelfReview.open_hold_for(ticket) is None

    def test_a_reviewer_ticket_has_no_self_review(self) -> None:
        ticket = Ticket.objects.create(overlay="test", role=Ticket.Role.REVIEWER, state=Ticket.State.TESTED)
        completed_self_review(ticket, "hold")

        assert SelfReview.latest_for(ticket) is None

    def test_a_task_completed_out_of_band_has_no_verdict(self) -> None:
        ticket = author_ticket()
        session = Session.objects.create(ticket=ticket, agent_id="review")
        task = Task.objects.create(ticket=ticket, session=session, phase="reviewing", status=Task.Status.COMPLETED)

        assert SelfReview.of_task(task) is None
        assert SelfReview.latest_for(ticket) is None


def _finding(severity: str, summary: str, *, kind: str = "note") -> dict[str, object]:
    return {"severity": severity, "summary": summary, "kind": kind, "file": "src/teatree/x.py", "line": 3}


class TestOnlyABlockingFindingHolds(TestCase):
    def test_a_hold_with_no_blocking_finding_is_merge_safe_and_keeps_its_findings(self) -> None:
        ticket = author_ticket()
        findings = [_finding("low", "verify-gates was incomplete in the slot"), _finding("medium", "plan is thin")]
        completed_self_review(ticket, "hold", findings=findings)

        review = SelfReview.latest_for(ticket)

        assert review is not None
        assert (review.verdict, review.is_hold) == ("merge_safe", False)
        assert [held.finding.summary for held in review.findings] == [
            "verify-gates was incomplete in the slot",
            "plan is thin",
        ]
        assert SelfReview.open_hold_for(ticket) is None

    def test_a_hold_with_one_blocking_finding_still_holds(self) -> None:
        ticket = author_ticket()
        completed_self_review(ticket, "hold", findings=[_finding("low", "nit"), _finding("high", "wrong total")])

        assert SelfReview.open_hold_for(ticket) is not None

    def test_findings_that_only_state_the_merge_request_is_not_open_yet_are_dropped(self) -> None:
        ticket = author_ticket()
        findings = [
            _finding("high", "Rubric #14 unmet: there is no MR head pipeline", kind="blocking"),
            _finding("high", "No merge request exists yet.", kind="blocking"),
            _finding("low", "no MR description"),
            _finding("low", "the architecture note still names the old switch"),
        ]
        completed_self_review(ticket, "hold", findings=findings)

        review = SelfReview.latest_for(ticket)

        assert review is not None
        assert not review.is_hold
        assert [held.finding.summary for held in review.findings] == [
            "the architecture note still names the old switch"
        ]

    def test_a_finding_that_only_the_merge_request_body_can_satisfy_never_holds_before_it_opens(self) -> None:
        for summary in (
            "rubric #7: the MR-body red proof is missing",
            "Rubric 7 unmet - the red proof in the MR body is missing.",
            "The pull request description is missing",
        ):
            ticket = author_ticket(issue_url=f"https://github.com/souliane/teatree/issues/{len(summary) + 9000}")
            completed_self_review(ticket, "hold", findings=[_finding("major", summary, kind="blocking")])

            review = SelfReview.latest_for(ticket)

            assert review is not None
            assert not review.is_hold, summary

    def test_a_defect_named_beside_the_merge_request_body_still_holds(self) -> None:
        ticket = author_ticket()
        summary = "the MR body red proof is missing because test_total never fails on the old code"
        completed_self_review(ticket, "hold", findings=[_finding("major", summary, kind="blocking")])

        assert SelfReview.open_hold_for(ticket) is not None

    def test_an_absence_statement_followed_by_a_blocking_defect_is_kept_and_holds(self) -> None:
        for summary in (
            "No MR exists yet: data loss in purge path",
            "No MR exists yet, but tests are red: test_foo fails on main",
            "No MR (the deletion bug in purge.py:40 wipes rows)",
        ):
            ticket = author_ticket(issue_url=f"https://github.com/souliane/teatree/issues/{len(summary) + 8000}")
            completed_self_review(ticket, "hold", findings=[_finding("critical", summary, kind="blocking")])

            review = SelfReview.latest_for(ticket)

            assert review is not None
            assert review.is_hold, summary
            assert [held.finding.summary for held in review.findings] == [summary]

    def test_a_blocking_finding_that_only_mentions_the_merge_request_is_kept_and_holds(self) -> None:
        ticket = author_ticket()
        findings = [
            _finding("high", "the new migration breaks the MR pipeline's migrate job"),
            _finding("major", "there is no MR description sanitiser, so the generated text lands unescaped"),
        ]
        completed_self_review(ticket, "hold", findings=findings)

        review = SelfReview.latest_for(ticket)

        assert review is not None
        assert review.is_hold
        assert len(review.findings) == 2

    def test_a_finding_the_reviewer_classed_blocking_holds_whatever_its_severity(self) -> None:
        for kind in ("blocking", ""):
            ticket = author_ticket(issue_url=f"https://github.com/souliane/teatree/issues/{len(kind) + 7001}")
            completed_self_review(ticket, "hold", findings=[_finding("medium", "wrong rounding", kind=kind)])

            assert SelfReview.open_hold_for(ticket) is not None, kind

    def test_an_absence_statement_that_opens_a_longer_argument_is_kept(self) -> None:
        ticket = author_ticket()
        argument = "No MR description, so " + "the template the renderer reads stays unvalidated and " * 3
        completed_self_review(ticket, "hold", findings=[_finding("high", argument, kind="blocking")])

        review = SelfReview.latest_for(ticket)

        assert review is not None
        assert review.is_hold
        assert [held.finding.summary for held in review.findings] == [argument]

    def test_a_blocking_finding_holds_whatever_its_severity_is_called(self) -> None:
        for severity in ("", "error", "P1", "severe"):
            ticket = author_ticket(issue_url=f"https://github.com/souliane/teatree/issues/{abs(hash(severity)) % 9000}")
            completed_self_review(
                ticket, "hold", findings=[_finding("low", "nit"), _finding(severity, "wrong total", kind="blocking")]
            )

            assert SelfReview.open_hold_for(ticket) is not None, severity

    def test_an_unverified_review_never_passes_whatever_its_findings(self) -> None:
        ticket = author_ticket()
        completed_self_review(ticket, "unverified", findings=[_finding("low", "could not run the build")])

        review = SelfReview.latest_for(ticket)

        assert review is not None
        assert (review.is_hold, review.passed) == (True, False)
        assert SelfReview.owed_before_open(ticket, HELD_SHA, queue_review=False)

    def test_a_hold_that_returned_no_finding_still_holds(self) -> None:
        ticket = author_ticket()
        completed_self_review(ticket, "hold", findings=[])

        assert SelfReview.open_hold_for(ticket) is not None


class TestAHoldAtAnotherHead(TestCase):
    def test_a_hold_of_an_earlier_head_does_not_hold_the_current_one(self) -> None:
        ticket = author_ticket()
        completed_self_review(ticket, "hold")

        assert SelfReview.open_hold_for(ticket, head=head(9)) is None
        assert SelfReview.open_hold_for(ticket, head=HELD_SHA) is not None
        assert SelfReview.open_hold_for(ticket) is not None


class TestTheDeliveryCycle(TestCase):
    def test_a_hold_from_a_shipped_cycle_does_not_govern_the_follow_up(self) -> None:
        ticket = author_ticket(state=Ticket.State.DELIVERED)
        completed_self_review(ticket, "hold")

        ticket.reopen_for_followup()
        ticket.save()

        assert SelfReview.latest_for(ticket) is None

    def test_a_hold_recorded_after_the_reopen_governs(self) -> None:
        ticket = author_ticket(state=Ticket.State.DELIVERED)
        completed_self_review(ticket, "merge_safe")
        ticket.reopen_for_followup()
        ticket.save()

        held = completed_self_review(ticket, "hold")

        review = SelfReview.open_hold_for(ticket)
        assert review is not None
        assert review.task_pk == held.pk


class TestHeldReviews(TestCase):
    def test_one_per_reviewing_task_however_many_attempts_re_reviews_of_a_head_each_count(self) -> None:
        ticket = author_ticket()
        many_attempts = completed_self_review(ticket, "hold", reviewed_sha=head(1), attempts=5)
        re_review = completed_self_review(ticket, "hold", reviewed_sha=head(1))
        moved = completed_self_review(ticket, "hold", reviewed_sha=head(2))
        completed_self_review(ticket, "merge_safe", reviewed_sha=head(3))

        assert {held.task_pk for held in SelfReview.newest_holds(ticket)} == {many_attempts.pk, re_review.pk, moved.pk}

    def test_a_task_counts_by_its_newest_verdict(self) -> None:
        ticket = author_ticket()
        cleared = completed_self_review(ticket, "hold")
        _attempt(cleared, self_review_result("merge_safe"))

        assert SelfReview.newest_holds(ticket) == []


class TestReworkReason(TestCase):
    def _hold(self, *findings: HeldFinding) -> SelfReview:
        return SelfReview(task_pk=7, verdict="hold", reviewed_sha=HELD_SHA, findings=findings)

    def test_each_finding_renders_whole_on_its_own_line_under_the_held_head(self) -> None:
        reason = self._hold(
            HeldFinding(Finding(severity="major", summary="untested branch", file="a.py", line=3)),
            HeldFinding(Finding(severity="major", summary=LONG_SUMMARY, file="b.py", line=9)),
        ).rework_reason()

        assert f"Code review HOLD at {HELD_SHA} (reviewing task 7)" in reason
        assert "\n- [major] a.py:3 — untested branch" in reason
        assert f"\n- [major] b.py:9 — {LONG_SUMMARY}" in reason

    def test_a_failure_scenario_rides_under_its_finding(self) -> None:
        held = HeldFinding.from_dict(
            {
                "severity": "major",
                "summary": "replay re-mints",
                "file": "a.py",
                "line": 1,
                "failure_scenario": FAILURE_SCENARIO,
            }
        )

        reason = self._hold(held).rework_reason()

        assert f"- [major] a.py:1 — replay re-mints\n  failure scenario: {FAILURE_SCENARIO}" in reason

    def test_a_hold_with_no_findings_points_at_the_task(self) -> None:
        assert "no finding to fix returned; read reviewing task 7" in self._hold().rework_reason()

    def test_the_reason_is_capped_with_an_explicit_elision(self) -> None:
        findings = [HeldFinding(Finding(severity="major", summary=f"{index:03d} " + "y" * 590)) for index in range(100)]

        reason = self._hold(*findings).rework_reason()

        assert len(reason) <= 16_000
        assert "000 " in reason
        assert "099 " not in reason
        assert "more finding(s) elided; read reviewing task 7's result" in reason.splitlines()[-1]
