import datetime as dt
import os
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.backends.issue_close import IssueCloseVerdict
from teatree.core.backend_protocols import IssueOpenState
from teatree.core.management.commands._ensure_pr_result import PR_UNKNOWN_DEFERRAL
from teatree.core.merge.partial_merge import MergedPrReading, PrLink
from teatree.core.modelkit.question_card import QuestionCard
from teatree.core.modelkit.task_failure_taxonomy import CANCELLED_PREFIX, FailureKind
from teatree.core.models import ImplementedIssueMarker, PullRequest, Session, Task, TaskAttempt, Ticket, Worktree
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.task import UNPUBLISHED_CHECKOUT_KEY
from teatree.core.notify_question_drains import reask_escalated_questions
from teatree.core.overlay_loader import get_overlay
from teatree.core.owner_question_message import render_text, shown_problems_for
from teatree.core.push.pr_withheld import HELD_MERGE_REQUEST
from teatree.started_tickets import asks, delivery, report
from teatree.started_tickets.evidence import Answer as ForgeAnswer
from teatree.started_tickets.evidence import Finding, forge_finding
from teatree.started_tickets.intake import assess
from teatree.started_tickets.recovery import owner_question_problems
from teatree.started_tickets.sweep import sweep
from tests._intake_kit import planned

_OVERLAY = "t3-teatree"
_SLUG = "example-group/tooling/example-factory"
_ISSUE = f"https://gitlab.com/{_SLUG}/-/work_items/{{}}"
_MR = f"https://gitlab.com/{_SLUG}/-/merge_requests/{{}}"
_TITLE = "Export the monthly report as a spreadsheet"
_MERGED_SHA = "b" * 40
_NOT_NEEDED = f"{CANCELLED_PREFIX}sweep 2026-11-10: not needed. Delivered elsewhere."


def _cancelled(
    number: int, *, source: str = "owner", state: str = Ticket.State.WORK_STARTED, **fields: object
) -> Ticket:
    """A started ticket whose last step a person or the system cancelled."""
    ticket = Ticket.objects.create(
        role=Ticket.Role.AUTHOR,
        state=state,
        overlay=_OVERLAY,
        issue_url=_ISSUE.format(number),
        extra={"issue_title": _TITLE},
        **fields,
    )
    task = Task.objects.create(
        ticket=ticket,
        session=Session.objects.create(ticket=ticket, agent_id="planning"),
        phase="planning",
        status=Task.Status.FAILED,
        failure_reason=_NOT_NEEDED,
        failure_kind=FailureKind.CANCELLED,
    )
    TaskAttempt.objects.create(
        task=task, ended_at=timezone.now(), exit_code=1, error=_NOT_NEEDED, result={"cancel_source": source}
    )
    return ticket


def _merge_request(ticket: Ticket, number: int, state: str) -> PullRequest:
    return PullRequest.objects.create(ticket=ticket, url=_MR.format(number), repo=_SLUG, iid=str(number), state=state)


def _forge_recorded_the_merge(ticket: Ticket, number: int) -> None:
    ticket.merge_extra(set_keys={"forge_merge_evidence": {"slug": _SLUG, "pr_id": number, "merged_sha": _MERGED_SHA}})


@contextmanager
def _forge(
    *,
    issue: IssueOpenState = IssueOpenState.OPEN,
    branches: ForgeAnswer = ForgeAnswer.NOTHING,
    reading: MergedPrReading | None = None,
    unshipped: tuple[tuple[str, str], ...] = (),
) -> Iterator[None]:
    """The forge's word on the issue, on the ticket's branches and on what its merged request left out."""
    with (
        patch(
            "teatree.started_tickets.delivery.issue_close_verdict",
            lambda _overlay, _url: IssueCloseVerdict(state=issue, reason="completed"),
        ),
        patch(
            "teatree.started_tickets.delivery.forge_finding",
            lambda _ticket: Finding("forge", branches, "a branch read in the test", unshipped),
        ),
        patch(
            "teatree.started_tickets.delivery.read_merged_pr_at",
            lambda _ticket, _latest: (reading if reading is not None else MergedPrReading(PrLink.CLOSING), ""),
        ),
    ):
        yield


def _task(ticket: Ticket, status: str, phase: str = "coding") -> Task:
    session = Session.objects.create(ticket=ticket, agent_id=phase)
    return Task.objects.create(ticket=ticket, session=session, phase=phase, status=status)


def _cards(ticket: Ticket) -> list[DeferredQuestion]:
    return list(DeferredQuestion.objects.filter(dedupe_marker__startswith=f"{asks.ASK_PREFIX}{ticket.pk}:"))


def _active(ticket: Ticket) -> list[Task]:
    return list(ticket.tasks.filter(status__in=Task.Status.active()))


def _past_deadline(card: DeferredQuestion) -> None:
    """A card an admin was shown a day ago: only a posted card takes its default."""
    DeferredQuestion.objects.filter(pk=card.pk).update(
        created_at=timezone.now() - dt.timedelta(hours=25), slack_ts="1700000000.000001"
    )


class TestDoneWorkIsSettledWithoutACard(TestCase):
    def test_a_ticket_whose_every_merge_request_merged_ends_merged_and_raises_no_card(self) -> None:
        ticket = _cancelled(668)
        _merge_request(ticket, 670, PullRequest.State.MERGED)
        _forge_recorded_the_merge(ticket, 670)

        with _forge():
            sweep()

        ticket.refresh_from_db()
        assert _cards(ticket) == []
        assert ticket.state == Ticket.State.MERGED
        assert ticket.extra[delivery.SETTLED_KEY]["as"] == "merged"
        assert ticket.extra[delivery.SETTLED_KEY]["evidence"]["merge_requests"] == ["merged"]

    def test_a_merge_without_a_relation_to_the_issue_keeps_started_work_open(self) -> None:
        ticket = _cancelled(669)
        _merge_request(ticket, 670, PullRequest.State.MERGED)
        _forge_recorded_the_merge(ticket, 670)

        with _forge(reading=MergedPrReading()):
            found = delivery.gather(ticket)
            outcome = next(outcome for outcome in sweep() if outcome.ticket == ticket.pk)

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED
        assert delivery.SETTLED_KEY not in ticket.extra
        assert "read again on the next tick" not in outcome.action
        assert "no verified link to the issue" in found.missing_words()
        assert "no verified link to the issue" in found.proof()["merge"]

    def test_an_independently_closed_issue_retires_with_an_unrelated_merge(self) -> None:
        ticket = _cancelled(689, source="system")
        _merge_request(ticket, 670, PullRequest.State.MERGED)
        _forge_recorded_the_merge(ticket, 670)

        with _forge(issue=IssueOpenState.CLOSED, branches=ForgeAnswer.SHIPPABLE, reading=MergedPrReading()):
            sweep()

        ticket.refresh_from_db()
        assert _cards(ticket) == []
        assert ticket.state == Ticket.State.IGNORED
        assert ticket.extra[delivery.SETTLED_KEY]["as"] == "retired"

    def test_a_deleted_or_closed_issue_with_no_open_merge_request_is_retired_without_a_card(self) -> None:
        for number, issue, deleted, branches in (
            (611, IssueOpenState.OPEN, True, ForgeAnswer.NOTHING),
            (696, IssueOpenState.CLOSED, False, ForgeAnswer.NOTHING),
            (697, IssueOpenState.CLOSED, False, ForgeAnswer.SHIPPABLE),
        ):
            with self.subTest(number=number):
                ticket = _cancelled(number, source="system", remote_missing=deleted)
                _merge_request(ticket, 800 + number, PullRequest.State.CLOSED)

                with _forge(issue=issue, branches=branches):
                    sweep()

                ticket.refresh_from_db()
                assert _cards(ticket) == []
                assert ticket.state == Ticket.State.IGNORED
                assert ticket.extra[delivery.SETTLED_KEY]["evidence"]["branches"] == str(branches)
                assert _active(ticket) == []

    def test_a_cancelled_step_retries_its_read_then_releases_intake_until_the_retry(self) -> None:
        ticket = _cancelled(692, source="system")
        with _forge(issue=IssueOpenState.UNKNOWN):
            assert assess(_OVERLAY, 1).holds
            sweep()
            assert assess(_OVERLAY, 1).holds
            sweep()
            assert not assess(_OVERLAY, 1).holds
            ticket.refresh_from_db()
            wait = ticket.active_wait()
            assert wait and "issue could not be read" in wait["reason"]
            assert "route" in wait["reason"]
        with _forge():
            sweep()
            assert not _active(ticket)
            after = dt.datetime.fromisoformat(wait["until"]) + dt.timedelta(seconds=1)
            with patch.object(timezone, "now", return_value=after):
                sweep()
        assert [task.phase for task in _active(ticket)] == ["planning"]
        assert not _cards(ticket)

    def test_an_unread_forge_answer_never_settles_and_never_asks(self) -> None:
        unreadable = MergedPrReading(unreadable="the body could not be read")
        for number, forge, merged in (
            (690, _forge(issue=IssueOpenState.CLOSED, branches=ForgeAnswer.UNKNOWN), False),
            (691, _forge(issue=IssueOpenState.CLOSED, reading=unreadable), True),
            (692, _forge(reading=unreadable), True),
            (693, _forge(issue=IssueOpenState.UNKNOWN), False),
        ):
            with self.subTest(number=number):
                ticket = _cancelled(number, source="system")
                if merged:
                    _merge_request(ticket, 700 + number, PullRequest.State.MERGED)
                    _forge_recorded_the_merge(ticket, 700 + number)

                with forge:
                    outcome = next(outcome for outcome in sweep() if outcome.ticket == ticket.pk)

                ticket.refresh_from_db()
                assert ticket.state == Ticket.State.WORK_STARTED
                assert _cards(ticket) == []
                assert _active(ticket) == []
                assert "read again on the next tick" in outcome.action

    def test_a_merge_request_attached_after_the_read_blocks_the_settlement(self) -> None:
        ticket = _cancelled(613, remote_missing=True)
        with _forge():
            found = delivery.gather(ticket)
        _merge_request(ticket, 614, PullRequest.State.OPEN)

        assert found.settlement is delivery.Settlement.RETIRED
        assert delivery.settle(ticket, found) is None

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED

    def test_a_dry_run_names_the_settlement_and_writes_nothing(self) -> None:
        ticket = _cancelled(612, remote_missing=True)

        with _forge():
            [outcome] = [outcome for outcome in sweep(dry_run=True) if outcome.ticket == ticket.pk]

        ticket.refresh_from_db()
        assert outcome.action.startswith("would settle the ticket as retired")
        assert ticket.state == Ticket.State.WORK_STARTED
        assert delivery.SETTLED_KEY not in ticket.extra


class TestWantedWorkIsCarriedOnWithoutACard(TestCase):
    def test_an_open_merge_request_resumes_the_next_step_with_the_evidence_in_its_reason(self) -> None:
        for number, source in ((671, "system"), (672, "owner")):
            with self.subTest(source=source):
                ticket = _cancelled(number, source=source)
                _merge_request(ticket, 750 + number, PullRequest.State.OPEN)

                with _forge(issue=IssueOpenState.CLOSED):
                    sweep()

                ticket.refresh_from_db()
                [task] = _active(ticket)
                assert _cards(ticket) == []
                assert ticket.state == Ticket.State.WORK_STARTED
                assert _TITLE in task.execution_reason
                assert "its merge request is open" in task.execution_reason

    def test_merged_work_the_forge_says_is_not_finished_is_carried_on(self) -> None:
        remainder = MergedPrReading(link=PrLink.NON_CLOSING, unmet=("Export the totals row",))
        for number, forge in ((694, _forge(branches=ForgeAnswer.SHIPPABLE)), (695, _forge(reading=remainder))):
            with self.subTest(number=number):
                ticket = _cancelled(number, source="system")
                _merge_request(ticket, 700 + number, PullRequest.State.MERGED)
                _forge_recorded_the_merge(ticket, 700 + number)

                with forge:
                    sweep()

                ticket.refresh_from_db()
                assert ticket.state == Ticket.State.WORK_STARTED
                assert _cards(ticket) == []
                assert len(_active(ticket)) == 1

    def test_a_system_cancel_on_an_open_issue_is_resumed_at_once(self) -> None:
        ticket = _cancelled(678, source="system")

        with _forge():
            sweep()

        assert _cards(ticket) == []
        assert [task.phase for task in _active(ticket)] == ["planning"]

    def test_a_dismissed_card_never_leaves_the_cancel_standing(self) -> None:
        ticket = _cancelled(679)
        with _forge():
            sweep()
        [card] = _cards(ticket)
        DeferredQuestion.consume(card.pk, dismissed_reason="the owner dismissed it")

        with _forge():
            sweep()

        assert [task.phase for task in _active(ticket)] == ["planning"]
        assert len(_cards(ticket)) == 1


class TestOnlyABusinessCallReachesTheOwner(TestCase):
    def test_a_person_cancel_on_an_open_issue_with_nothing_shipped_asks_and_takes_no_default_after_silence(
        self,
    ) -> None:
        ticket = _cancelled(673)

        with _forge():
            sweep()

        [card] = _cards(ticket)
        options = QuestionCard.from_row(card.evidence, card.options_json).options
        assert [(option.label, option.recommended) for option in options] == [
            ("resume", True),
            ("ignore", False),
        ]
        assert "I bump this card until you answer" in card.evidence["if_unanswered"]
        assert render_text(card).splitlines()[1] == f"<{ticket.issue_url}|{_TITLE}>"
        assert "state work started" in card.evidence["quoted"]
        assert "it has no merge request" in card.evidence["quoted"]
        assert _active(ticket) == []

        _past_deadline(card)
        with _forge():
            sweep()
            sweep()

        assert _active(ticket) == []

    def test_the_card_passes_every_owner_question_check_and_never_says_park(self) -> None:
        ticket = _cancelled(674)

        with _forge():
            sweep()

        [card] = _cards(ticket)
        rebuilt = QuestionCard.from_row(card.evidence, card.options_json)
        assert rebuilt is not None
        assert rebuilt.problems(card.question) == []
        assert shown_problems_for(card) == []
        assert owner_question_problems(card) == []
        assert "park" not in render_text(card).casefold()
        assert len(card.evidence["checked"]) == 4

    def test_a_halt_card_leads_its_failure_with_the_evidence_and_takes_no_default_after_silence(self) -> None:
        ticket = _cancelled(680)
        _merge_request(ticket, 770, PullRequest.State.OPEN)
        failure = "The testing step stopped twice on the same failing check."

        with _forge():
            card = asks.record_evidenced_ask(
                ticket, asks.AskKind.HALT, asks.Asking(0, failure, timezone.now()), evidence=delivery.gather(ticket)
            )

        assert card.evidence["quoted"].endswith(f"state work started; its merge request is open. {failure}")
        assert card.evidence[asks.RECOMMENDED_KEY] == "investigate"
        assert "I bump this card until you answer" in card.evidence["if_unanswered"]
        assert asks.pending_asks()[ticket.pk].kind is asks.AskKind.HALT
        assert shown_problems_for(card) == []


def _cancel_again(ticket: Ticket, phase: str) -> Task:
    task = _task(ticket, Task.Status.FAILED, phase)
    Task.objects.filter(pk=task.pk).update(failure_reason=_NOT_NEEDED, failure_kind=FailureKind.CANCELLED)
    TaskAttempt.objects.create(
        task=task, ended_at=timezone.now(), exit_code=1, error=_NOT_NEEDED, result={"cancel_source": "owner"}
    )
    return task


class TestACancelCardIsOnePerTicketAndPhase(TestCase):
    def test_a_second_cancel_of_the_same_phase_while_its_card_is_open_asks_nothing_more(self) -> None:
        ticket = _cancelled(684)
        with _forge():
            sweep()
        [card] = _cards(ticket)

        _cancel_again(ticket, "planning")
        with _forge():
            sweep()

        assert [row.pk for row in _cards(ticket)] == [card.pk]
        assert DeferredQuestion.objects.get(pk=card.pk).is_pending


class TestAnAnswerNeverRemintsFinishedWork(TestCase):
    def test_a_resume_answer_on_work_that_merged_since_settles_it_and_retires_its_outstanding_tasks(self) -> None:
        ticket = _cancelled(675)
        with _forge():
            sweep()
        [card] = _cards(ticket)
        _merge_request(ticket, 760, PullRequest.State.MERGED)
        _forge_recorded_the_merge(ticket, 760)
        outstanding = [_task(ticket, Task.Status.PENDING), _task(ticket, Task.Status.CLAIMED, "testing")]
        card.apply_answer("resume", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)

        with _forge():
            sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.MERGED
        assert _active(ticket) == []
        for task in outstanding:
            task.refresh_from_db()
            assert task.status == Task.Status.FAILED
            assert task.failure_reason.startswith("superseded: the ticket is settled")


class TestASettledTicketsCardsStopBeingReminded(TestCase):
    def test_the_pending_card_of_a_ticket_that_left_the_started_states_is_closed_and_never_bumped(self) -> None:
        now = timezone.now()
        ticket = _cancelled(676)
        with _forge():
            sweep()
        [card] = _cards(ticket)
        DeferredQuestion.objects.filter(pk=card.pk).update(
            slack_channel="D-OWNER",
            slack_ts=f"{(now - dt.timedelta(hours=5)).timestamp():.6f}",
            composed_at=now,
            created_at=now - dt.timedelta(hours=5),
        )
        backend = MagicMock()
        backend.post_message.return_value = {"ok": True, "ts": "1.000000"}
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.IGNORED)

        with (
            patch("teatree.started_tickets.delivery.resolve_owner_dm_backend", return_value=(backend, None)),
            self.captureOnCommitCallbacks(execute=True),
        ):
            sweep()
        bumped, candidates = reask_escalated_questions(user_id="U0OWNER", backend=backend, now=now)

        card.refresh_from_db()
        assert card.dismissed_at is not None
        assert card.dismissed_reason == "the ticket is settled: the ticket is now ignored"
        assert (bumped, candidates) == (0, 0)
        backend.post_message.assert_not_called()
        [edit] = backend.update_message.call_args_list
        assert "Closed by the factory: the ticket is now ignored." in edit.kwargs["text"]


class TestACardRaisedBeforeTheEvidenceIsDecidedFromIt(TestCase):
    def _legacy(self, ticket: Ticket, kind: asks.AskKind = asks.AskKind.CANCEL) -> DeferredQuestion:
        card = asks.record_ask(ticket, kind, anchor_pk=ticket.tasks.get().pk, problem="cancelled", now=timezone.now())
        # Worded as the code before the evidence read raised it, so core's dismissed-question dedupe sees a new text.
        legacy = f"What should the factory do with the started ticket <{ticket.issue_url}|this ticket>?"
        DeferredQuestion.objects.filter(pk=card.pk).update(question=legacy)
        card.refresh_from_db()
        return card

    def test_a_legacy_card_on_finished_work_is_closed_and_its_outstanding_tasks_retired(self) -> None:
        ticket = _cancelled(682, source="system")
        card = self._legacy(ticket)
        outstanding = [_task(ticket, Task.Status.PENDING), _task(ticket, Task.Status.CLAIMED, "testing")]
        Ticket.objects.filter(pk=ticket.pk).update(remote_missing=True)

        with _forge():
            sweep()

        ticket.refresh_from_db()
        card.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED
        assert card.dismissed_at is not None
        assert [Task.objects.get(pk=task.pk).status for task in outstanding] == [Task.Status.FAILED] * 2

    def test_a_legacy_card_on_an_open_merge_request_is_closed_and_the_work_carried_on(self) -> None:
        ticket = _cancelled(681, source="system")
        _merge_request(ticket, 780, PullRequest.State.OPEN)
        card = self._legacy(ticket)

        with _forge():
            sweep()

        card.refresh_from_db()
        assert card.dismissed_at is not None
        assert card.dismissed_reason == "decided by the factory from the ticket's evidence"
        assert len(_active(ticket)) == 1
        assert [row.pk for row in _cards(ticket)] == [card.pk]

    def test_a_legacy_card_on_a_business_call_is_asked_again_once_with_its_evidence(self) -> None:
        ticket = _cancelled(683)
        legacy = self._legacy(ticket)

        with _forge(), patch("teatree.started_tickets.sweep.delivery.gather", wraps=delivery.gather) as reads:
            sweep()
            sweep()

        legacy.refresh_from_db()
        [fresh] = [card for card in _cards(ticket) if card.pk != legacy.pk]
        assert reads.call_count == 1
        assert legacy.dismissed_at is not None
        assert fresh.dedupe_marker == legacy.dedupe_marker
        assert fresh.evidence["about"]["title"] == _TITLE
        assert fresh.evidence[asks.RECOMMENDED_KEY] == asks.Answer.RESUME.value


def _in_review(number: int) -> Ticket:
    return Ticket.objects.create(
        role=Ticket.Role.AUTHOR,
        state=Ticket.State.REVIEW_REQUESTED,
        overlay=_OVERLAY,
        issue_url=_ISSUE.format(number),
        extra={"issue_title": _TITLE},
    )


class TestAnInReviewTicketWithNoLiveMergeRequestIsSettledByTheSweep(TestCase):
    def test_closed_or_unrecorded_work_retires_and_merged_work_ends_merged(self) -> None:
        closed, unrecorded, merged = _in_review(901), _in_review(902), _in_review(903)
        _merge_request(closed, 911, PullRequest.State.CLOSED)
        _merge_request(merged, 913, PullRequest.State.MERGED)
        _forge_recorded_the_merge(merged, 913)

        with _forge():
            sweep()

        for ticket in (closed, unrecorded, merged):
            ticket.refresh_from_db()
        assert (closed.state, unrecorded.state, merged.state) == (
            Ticket.State.IGNORED,
            Ticket.State.IGNORED,
            Ticket.State.MERGED,
        )
        assert closed.extra[delivery.SETTLED_KEY]["as"] == "retired"

    def test_an_unrecorded_one_the_forge_still_holds_is_read_once_per_wait_and_named_once_it_waited_before(
        self,
    ) -> None:
        ticket = _in_review(904)
        reads: list[int] = []

        def finding(read: Ticket) -> Finding:
            reads.append(read.pk)
            return Finding("forge", ForgeAnswer.SHIPPABLE, "a branch read in the test")

        windows = []
        with _forge(), patch("teatree.started_tickets.delivery.forge_finding", finding):
            for _window in range(3):
                for _tick in range(3):
                    sweep()
                windows.append((len(reads), ticket.issue_url in report.idle_summary().tickets))
                _lapse_the_wait(ticket)

        ticket.refresh_from_db()
        assert windows == [(1, False), (2, True), (3, True)]
        assert ticket.state == Ticket.State.REVIEW_REQUESTED

    def test_a_stopped_one_the_forge_still_holds_is_read_once_per_wait_and_never_retired(self) -> None:
        ticket = _stopped(_cancelled(905, source="system", state=Ticket.State.CODED))
        reads: list[int] = []

        def finding(read: Ticket) -> Finding:
            reads.append(read.pk)
            return Finding("forge", ForgeAnswer.UNKNOWN, "the read failed in the test")

        counts = []
        with _forge(), patch("teatree.started_tickets.delivery.forge_finding", finding):
            for _window in range(2):
                for _tick in range(3):
                    sweep()
                counts.append(len(reads))
                _lapse_the_wait(ticket)

        ticket.refresh_from_db()
        assert counts == [1, 2]
        assert ticket.state == Ticket.State.CODED


def _lapse_the_wait(ticket: Ticket) -> None:
    ticket.refresh_from_db()
    wait = dict(ticket.extra["recorded_wait"])
    deadline = timezone.now() - dt.timedelta(minutes=1)
    wait["until"] = deadline.isoformat()
    Ticket.objects.filter(pk=ticket.pk).update(
        extra={**ticket.extra, "recorded_wait": wait}, recorded_wait_deadline=deadline
    )


def _git(*args: str) -> str:
    return subprocess.run(
        ["git", "-c", "user.name=t", "-c", "user.email=t@t", *args], check=True, capture_output=True, text=True
    ).stdout


def _published_checkout(tmp_path: Path) -> Path:
    remote, checkout = tmp_path / "remote.git", tmp_path / "checkout"
    _git("init", "-q", "--bare", "-b", "main", str(remote))
    _git("clone", "-q", str(remote), str(checkout))
    _git("-C", str(checkout), "commit", "-q", "--allow-empty", "-m", "published")
    _git("-C", str(checkout), "push", "-q", "origin", "main")
    return checkout


def _ticket_on(checkout: Path, number: int, *, branch: str = "main", **fields: object) -> Ticket:
    ticket = _cancelled(number, source="system", **fields)
    Worktree.objects.create(
        ticket=ticket, overlay=_OVERLAY, repo_path=str(checkout), branch=branch, extra={"worktree_path": str(checkout)}
    )
    return ticket


def _stopped_over_a_commit_on_no_remote(tmp_path: Path, number: int) -> Ticket:
    checkout = _published_checkout(tmp_path)
    _git("-C", str(checkout), "commit", "-q", "--allow-empty", "-m", "work no remote holds")
    ticket = _ticket_on(checkout, number, state=Ticket.State.PLAN_RECORDED)
    TaskAttempt.objects.filter(task__ticket=ticket).update(result={"cancel_source": "system", "cancel_kind": "stop"})
    return ticket


def _stopped(ticket: Ticket) -> Ticket:
    TaskAttempt.objects.filter(task__ticket=ticket).update(result={"cancel_source": "system", "cancel_kind": "stop"})
    return ticket


class TestRetiringDeclinesTheIssueWithoutUndoingACompletedOne(TestCase):
    def test_a_claim_in_flight_or_given_up_is_declined_and_a_completed_one_stays_completed(self) -> None:
        for number, state in enumerate(
            (
                ImplementedIssueMarker.State.DISPATCHED,
                ImplementedIssueMarker.State.ABANDONED,
                ImplementedIssueMarker.State.COMPLETED,
            ),
            start=640,
        ):
            with self.subTest(state=state):
                ticket = _stopped(_cancelled(number, source="system"))
                ImplementedIssueMarker.objects.create(
                    issue_url=ticket.issue_url, overlay=_OVERLAY, ticket=ticket, state=state
                )

                with _forge():
                    sweep()

                ticket.refresh_from_db()
                kept = ImplementedIssueMarker.State.COMPLETED
                assert ticket.state == Ticket.State.IGNORED
                assert ImplementedIssueMarker.objects.get(issue_url=ticket.issue_url).state == (
                    kept if state == kept else ImplementedIssueMarker.State.DECLINED
                )


class TestAStoppedTicketWithNoRecordedMergeRequestIsRetiredOnlyOnTheForgesWord(TestCase):
    def test_a_coded_or_tested_one_is_retired_only_when_the_forge_holds_no_unmerged_branch(self) -> None:
        cases = [
            (state, answer)
            for state in (Ticket.State.CODED, Ticket.State.TESTED)
            for answer in (ForgeAnswer.NOTHING, ForgeAnswer.SHIPPABLE, ForgeAnswer.UNKNOWN)
        ]
        for number, (state, answer) in enumerate(cases, start=950):
            with self.subTest(state=state, answer=answer):
                ticket = _stopped(_cancelled(number, source="system", state=state))

                with _forge(branches=answer):
                    sweep()

                ticket.refresh_from_db()
                retired = answer is ForgeAnswer.NOTHING
                assert (ticket.state == Ticket.State.IGNORED) is retired
                assert ImplementedIssueMarker.objects.filter(issue_url=ticket.issue_url).exists() is retired
                assert (ticket.active_wait() is None) is retired

    def test_a_ticket_with_no_issue_is_retired_unless_the_forge_holds_a_branch_it_recorded(self) -> None:
        bare, clean, holding = (_stopped(_cancelled(960 + n, source="system")) for n in range(3))
        Ticket.objects.filter(pk__in=[bare.pk, clean.pk, holding.pk]).update(issue_url="", repos=[_SLUG])
        Ticket.objects.filter(pk=bare.pk).update(repos=[])
        for ticket, branch in ((clean, "961-clean"), (holding, "962-work")):
            Worktree.objects.create(ticket=ticket, overlay=_OVERLAY, repo_path=_SLUG, branch=branch)
        forge = MagicMock()
        forge.list_unshipped_branches.side_effect = lambda *, repo, prefix: ["962-work"] if prefix == "962-work" else []
        opened = MagicMock(return_value={"url": _MR.format(962), "branch": "962-work"})

        with (
            patch("teatree.started_tickets.delivery.forge_finding", forge_finding),
            patch(_ENSURE_REMOTE_PR, opened),
            patch("teatree.started_tickets.evidence.get_overlay"),
            patch("teatree.started_tickets.evidence.get_code_host_for_url", return_value=forge) as host_for,
        ):
            sweep()

        for ticket in (bare, clean, holding):
            ticket.refresh_from_db()
        assert (bare.state, clean.state, holding.state) == (
            Ticket.State.IGNORED,
            Ticket.State.IGNORED,
            Ticket.State.WORK_STARTED,
        )
        assert holding.active_wait() is not None
        assert [call.args[:2] for call in opened.call_args_list] == [(_SLUG, "962-work")]
        assert {call.args[1] for call in host_for.call_args_list} == {f"https://gitlab.com/{_SLUG}"}

    def test_a_task_created_after_the_evidence_was_read_blocks_the_settlement_and_is_left_alone(self) -> None:
        ticket = _cancelled(615, remote_missing=True)
        with _forge():
            found = delivery.gather(ticket)
        later = _task(ticket, Task.Status.PENDING)

        assert found.settlement is delivery.Settlement.RETIRED
        assert delivery.settle(ticket, found) is None

        ticket.refresh_from_db()
        later.refresh_from_db()
        assert (ticket.state, later.status) == (Ticket.State.WORK_STARTED, Task.Status.PENDING)


_OWED_BRANCH = "factory/970-fix-the-work"
_OWED = ((_SLUG, _OWED_BRANCH),)
_ENSURE_REMOTE_PR = "teatree.started_tickets.owed_merge_request.ensure_remote_pr"
_REFUSAL = "permission denied: this token may not open a merge request here"


def _conventional_title(*, branch: str, subject: str, body: str, issue_url: str) -> str:
    """An instance's title grammar: the built-in overlay keeps the subject, an instance's own builder shapes it."""
    del branch, body
    return f"fix: {subject} ({issue_url})"


def _owed_ticket(number: int, *, in_review: bool) -> Ticket:
    return _in_review(number) if in_review else _stopped(_cancelled(number, source="system", state=Ticket.State.CODED))


def _ticks_after_the_wait(ticket: Ticket, requests: MagicMock, ticks: int = 1) -> None:
    ticket.refresh_from_db()
    if ticket.active_wait() is not None:
        _lapse_the_wait(ticket)
    with _forge(branches=ForgeAnswer.SHIPPABLE, unshipped=_OWED), patch(_ENSURE_REMOTE_PR, requests):
        for _tick in range(ticks):
            sweep()


class TestABranchTheForgeHoldsWithNoMergeRequestRecordedGetsItsRequestOpened(TestCase):
    def test_the_request_is_opened_once_per_wait_and_the_ticket_follows_the_normal_paths_after(self) -> None:
        for number, in_review in ((970, False), (971, True)):
            with self.subTest(in_review=in_review):
                ticket = _owed_ticket(number, in_review=in_review)
                opened = MagicMock(return_value={"url": _MR.format(number), "branch": _OWED_BRANCH})

                with (
                    _forge(branches=ForgeAnswer.SHIPPABLE, unshipped=_OWED),
                    patch(_ENSURE_REMOTE_PR, opened),
                    patch.object(get_overlay(_OVERLAY), "build_pr_title", _conventional_title),
                ):
                    [preview] = [o for o in sweep(dry_run=True) if o.ticket == ticket.pk]
                    for _tick in range(3):
                        sweep()
                    within_the_wait = opened.call_count
                _ticks_after_the_wait(ticket, opened)

                row = PullRequest.objects.get(ticket=ticket)
                title = opened.call_args.args[2].title
                assert preview.action == "would open the merge request the forge's branch of this ticket owes"
                assert (within_the_wait, opened.call_count) == (1, 1)
                assert (title.startswith("fix: "), ticket.issue_url in title) == (True, True)
                assert (row.url, row.state) == (_MR.format(number), PullRequest.State.OPEN)
                assert _cards(ticket) == []

    def test_a_refusal_raises_one_card_that_holds_nothing_and_silence_keeps_trying(self) -> None:
        for number, in_review in ((972, False), (975, True)):
            with self.subTest(in_review=in_review):
                ticket = _owed_ticket(number, in_review=in_review)
                state = ticket.state
                refused = MagicMock(return_value={"error": _REFUSAL, "branch": _OWED_BRANCH})

                _ticks_after_the_wait(ticket, refused, ticks=3)
                within_the_wait = refused.call_count
                _ticks_after_the_wait(ticket, refused)
                [card] = _cards(ticket)
                labels = [option.label for option in QuestionCard.from_row(card.evidence, card.options_json).options]
                opened = MagicMock(return_value={"url": _MR.format(number), "branch": _OWED_BRANCH})
                _ticks_after_the_wait(ticket, opened, ticks=2)

                ticket.refresh_from_db()
                card.refresh_from_db()
                assert (within_the_wait, refused.call_count) == (1, 2)
                assert labels == [asks.Answer.REWORK.shown_label, asks.Answer.INVESTIGATE.shown_label]
                assert (shown_problems_for(card), owner_question_problems(card)) == ([], [])
                assert _REFUSAL in card.evidence["failure"]
                assert ticket.state == state
                assert card.dismissed_at is not None
                assert PullRequest.objects.get(ticket=ticket).state == PullRequest.State.OPEN

    def test_a_held_request_names_what_it_waits_for_and_raises_no_card(self) -> None:
        ticket = _owed_ticket(979, in_review=False)
        wait = f"{HELD_MERGE_REQUEST}the owner's answer"
        held = MagicMock(return_value={"skipped": wait, "branch": _OWED_BRANCH})

        _ticks_after_the_wait(ticket, held)

        ticket.refresh_from_db()
        assert f"held: {_OWED_BRANCH}: {wait}" in ticket.active_wait()["reason"]
        assert _cards(ticket) == []

    def test_an_answer_to_investigate_starts_a_run_on_the_refusal_and_try_again_opens_it_once_more(self) -> None:
        for number, in_review in ((976, False), (977, True)):
            with self.subTest(in_review=in_review):
                ticket = planned(_owed_ticket(number, in_review=in_review))
                refused = MagicMock(return_value={"error": _REFUSAL, "branch": _OWED_BRANCH})
                _ticks_after_the_wait(ticket, refused)
                [card] = _cards(ticket)
                before = set(ticket.tasks.values_list("pk", flat=True))
                card.apply_answer("investigate", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)

                _ticks_after_the_wait(ticket, refused)

                card.refresh_from_db()
                [run] = ticket.tasks.exclude(pk__in=before)
                assert _REFUSAL in run.execution_reason
                assert card.applied_at is not None
                assert refused.call_count == 1

        ticket = _owed_ticket(978, in_review=False)
        refused = MagicMock(return_value={"error": _REFUSAL, "branch": _OWED_BRANCH})
        _ticks_after_the_wait(ticket, refused)
        [card] = _cards(ticket)
        card.apply_answer("try again", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)
        _ticks_after_the_wait(ticket, refused)

        card.refresh_from_db()
        assert (refused.call_count, card.applied_at is not None, len(_cards(ticket))) == (2, True, 1)

    def test_a_reply_that_names_no_option_goes_to_the_coordinator_and_a_finished_ticket_closes_its_card(self) -> None:
        ticket = _owed_ticket(979, in_review=False)
        refused = MagicMock(return_value={"error": _REFUSAL, "branch": _OWED_BRANCH})
        _ticks_after_the_wait(ticket, refused)
        [card] = _cards(ticket)
        Ticket.objects.filter(pk=ticket.pk).update(state=Ticket.State.MERGED)

        _ticks_after_the_wait(ticket, refused)

        card.refresh_from_db()
        assert card.dismissed_at is not None

        other = _owed_ticket(980, in_review=False)
        _ticks_after_the_wait(other, refused)
        [asked] = _cards(other)
        asked.apply_answer("ask the platform team first", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)
        asked_before = refused.call_count
        with patch("teatree.started_tickets.coordinator_reply.hand_card_order", return_value=41) as handed:
            _ticks_after_the_wait(other, refused)

        assert (handed.call_count, refused.call_count) == (1, asked_before)

    def test_a_forge_that_would_not_answer_is_asked_again_after_the_wait_with_no_card(self) -> None:
        ticket = _owed_ticket(973, in_review=False)
        unread = MagicMock(return_value={"error": PR_UNKNOWN_DEFERRAL, "branch": _OWED_BRANCH})

        with _forge(branches=ForgeAnswer.SHIPPABLE, unshipped=_OWED), patch(_ENSURE_REMOTE_PR, unread):
            sweep()
            sweep()

        ticket.refresh_from_db()
        assert unread.call_count == 1
        assert _cards(ticket) == []
        assert ticket.active_wait() is not None

    def test_an_access_the_factory_lacks_is_waited_on_with_no_card_and_asked_again_after_the_wait(self) -> None:
        ticket = _owed_ticket(982, in_review=False)
        lacking = MagicMock(
            return_value={"error": "capability_missing: mr_write on example/skills: x", "branch": _OWED_BRANCH}
        )

        _ticks_after_the_wait(ticket, lacking, ticks=2)
        within_the_wait = lacking.call_count
        _ticks_after_the_wait(ticket, lacking)

        assert (within_the_wait, lacking.call_count) == (1, 2)
        assert _cards(ticket) == []

    def test_the_seat_of_such_a_ticket_is_freed_by_settling_it(self) -> None:
        ticket = _owed_ticket(974, in_review=False)
        opened = MagicMock(return_value={"url": _MR.format(974), "branch": _OWED_BRANCH})
        _ticks_after_the_wait(ticket, opened)
        held = assess(_OVERLAY, 10).holders

        PullRequest.objects.filter(ticket=ticket).update(state=PullRequest.State.CLOSED)
        _ticks_after_the_wait(ticket, opened)

        ticket.refresh_from_db()
        assert ticket.issue_url in held
        assert ticket.state == Ticket.State.IGNORED
        assert ticket.issue_url not in assess(_OVERLAY, 10).holders
        assert opened.call_count == 1


class TestTheOwedRequestIsOpenedUnderTheTicketsOwnOverlay(TestCase):
    def test_the_credential_labels_and_validation_come_from_the_tickets_overlay_not_the_ambient_one(self) -> None:
        own, ambient = get_overlay(_OVERLAY), MagicMock()
        ambient.config.gitlab_url = "https://gitlab.com"
        ambient.config.pr_auto_labels = ["ambient-label"]
        ambient.validate_pr.return_value = {"errors": ["the ambient overlay's rule"], "warnings": []}
        project = "example-org/app"
        host = MagicMock()
        host.fetch_open_pr_url_for_branch.return_value = ""
        host.list_unshipped_branches.return_value = [_OWED_BRANCH]
        host.is_assignable.return_value = False
        host.current_user.return_value = "factory"
        host.create_pr.return_value = {"web_url": _MR.format(981)}
        host.get_mr_approvals.return_value = {"approvals_left": 1, "approved_by": [], "unresolved_resolvable": 0}
        host.fetch_pr_author.return_value = "factory"
        provider = MagicMock()
        provider.get_code_host_for_url.return_value = host
        ticket = _owed_ticket(981, in_review=False)
        remote = "teatree.core.management.commands._ensure_pr_remote"

        with (
            _forge(branches=ForgeAnswer.SHIPPABLE, unshipped=((project, _OWED_BRANCH),)),
            patch.dict(os.environ, {"T3_OVERLAY_NAME": "t3-ambient"}),
            patch(
                "teatree.core.overlay_loader._discover_overlays",
                return_value={"t3-ambient": ambient, _OVERLAY: own},
            ),
            patch.object(own.config, "pr_auto_labels", ["ticket-label"]),
            patch.object(own, "build_pr_title", _conventional_title),
            patch(f"{remote}.get_backend_provider", return_value=provider),
            patch(f"{remote}.unreachable_control_db_reason", return_value=None),
            patch(
                "teatree.core.management.commands._ensure_pr.verify_pr_exists",
                return_value=MagicMock(confirmed=True),
            ),
        ):
            sweep()

        assert [call.args[0] for call in provider.get_code_host_for_url.call_args_list] == [own]
        assert host.create_pr.call_args.args[0].labels == ["ticket-label"]
        assert PullRequest.objects.get(ticket=ticket).url == _MR.format(981)
        assert _cards(ticket) == []


class TestADryRunAgreesWithTheLiveRun(TestCase):
    def test_an_unrecorded_in_review_ticket_is_previewed_as_what_the_forge_says_and_the_live_run_does(self) -> None:
        for number, branches in enumerate((ForgeAnswer.NOTHING, ForgeAnswer.SHIPPABLE, ForgeAnswer.UNKNOWN), start=920):
            with self.subTest(branches=branches):
                ticket = _in_review(number)

                with _forge(branches=branches):
                    [preview] = [o for o in sweep(dry_run=True) if o.ticket == ticket.pk]
                    [live] = [o for o in sweep() if o.ticket == ticket.pk]

                ticket.refresh_from_db()
                settled = branches is ForgeAnswer.NOTHING
                assert preview.action.startswith("would settle the ticket as retired") is settled
                assert live.action.startswith("settled the ticket as retired") is settled
                assert (ticket.state == Ticket.State.IGNORED) is settled

    def test_merged_work_is_previewed_as_settled_only_once_the_forge_confirms_the_merge_left_nothing_out(self) -> None:
        ticket = _in_review(930)
        _merge_request(ticket, 931, PullRequest.State.MERGED)
        _forge_recorded_the_merge(ticket, 931)
        remainder = MergedPrReading(link=PrLink.NON_CLOSING, unmet=("Export the totals row",))

        with _forge(reading=remainder):
            [preview] = [o for o in sweep(dry_run=True) if o.ticket == ticket.pk]
            [live] = [o for o in sweep() if o.ticket == ticket.pk]

        ticket.refresh_from_db()
        assert "once the forge confirms the merge left nothing out" in preview.action
        assert not live.action.startswith("settled")
        assert ticket.state == Ticket.State.REVIEW_REQUESTED


def _landed_checkout(tmp_path: Path) -> Path:
    """A checkout on ``feature`` whose one commit was pushed and merged into main."""
    checkout = _published_checkout(tmp_path)
    _git("-C", str(checkout), "checkout", "-q", "-b", "feature")
    _git("-C", str(checkout), "commit", "-q", "--allow-empty", "-m", "the change")
    _git("-C", str(checkout), "push", "-q", "origin", "feature")
    _git("-C", str(checkout), "checkout", "-q", "main")
    _git("-C", str(checkout), "merge", "-q", "--no-ff", "-m", "merge the change", "feature")
    _git("-C", str(checkout), "push", "-q", "origin", "main")
    _git("-C", str(checkout), "remote", "set-head", "origin", "main")
    _git("-C", str(checkout), "checkout", "-q", "feature")
    return checkout


def _second_checkout(ticket: Ticket, checkout: Path, branch: str) -> None:
    Worktree.objects.create(
        ticket=ticket, overlay=_OVERLAY, repo_path=str(checkout), branch=branch, extra={"worktree_path": str(checkout)}
    )


class TestStartedTicketsDelivery:
    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("change", "missing"),
        [("commit", "1 commit sits only in its checkout"), ("untracked", "its checkout holds uncommitted changes")],
    )
    def test_work_only_in_the_checkout_is_never_settled_and_is_carried_on(
        self, tmp_path: Path, change: str, missing: str
    ) -> None:
        checkout = _published_checkout(tmp_path)
        if change == "commit":
            _git("-C", str(checkout), "commit", "-q", "--allow-empty", "-m", "work no remote holds")
        else:
            (checkout / "report_export.py").write_text("print('new')\n")
        ticket = _ticket_on(checkout, 677, remote_missing=True)

        with _forge():
            sweep()

        ticket.refresh_from_db()
        [task] = _active(ticket)
        assert ticket.state == Ticket.State.WORK_STARTED
        assert missing in task.execution_reason

    @pytest.mark.django_db
    def test_a_stopped_ticket_is_retired_on_an_admins_answer_only_once_its_checkout_commit_is_on_the_forge(
        self,
        tmp_path: Path,
    ) -> None:
        silent = _stopped_over_a_commit_on_no_remote(tmp_path / "silent", 679)
        let_go = _stopped_over_a_commit_on_no_remote(tmp_path / "let-go", 680)

        with _forge():
            sweep()
            [silent_card], [let_go_card] = _cards(silent), _cards(let_go)
            _past_deadline(silent_card)
            let_go_card.apply_answer("ignore", resolved_via=DeferredQuestion.ResolvedVia.LOCAL)
            with patch("teatree.core.models.blocked_work.request_landing") as landing:
                sweep()
                sweep()
            let_go.refresh_from_db()
            assert let_go.state == Ticket.State.PLAN_RECORDED
            assert landing.called
            _git("-C", str(tmp_path / "let-go" / "checkout"), "push", "-q", "origin", "main")
            sweep()

        silent.refresh_from_db()
        let_go.refresh_from_db()
        assert "1 commit sits only in its checkout" in silent_card.evidence["quoted"]
        assert (silent.state, _active(silent)) == (Ticket.State.PLAN_RECORDED, [])
        assert let_go.state == Ticket.State.IGNORED

    @pytest.mark.django_db
    @pytest.mark.parametrize("work", ["an untracked file", "a run's record of unpublished work"])
    def test_a_stopped_ticket_keeps_work_only_a_checkout_or_a_run_holds_and_asks_once(
        self, tmp_path: Path, work: str
    ) -> None:
        checkout = _published_checkout(tmp_path)
        if work == "an untracked file":
            (checkout / "report_export.py").write_text("print('new')\n")
        ticket = _stopped(_ticket_on(checkout, 690, state=Ticket.State.PLAN_RECORDED))
        if work != "an untracked file":
            ticket.merge_extra(set_keys={UNPUBLISHED_CHECKOUT_KEY: "2 commits on no remote"})

        with _forge():
            first, second = sweep(), sweep()

        ticket.refresh_from_db()
        [card] = _cards(ticket)
        card_text = QuestionCard.from_row(card.evidence, card.options_json)
        assert (ticket.state, _active(ticket)) == (Ticket.State.PLAN_RECORDED, [])
        assert delivery.SETTLED_KEY not in ticket.extra
        assert not ImplementedIssueMarker.objects.filter(issue_url=ticket.issue_url).exists()
        assert card_text is not None
        assert "person" not in card_text.blocker
        assert "retries" not in " ".join(card_text.checked)
        assert next(o.action for o in first if o.ticket == ticket.pk).startswith("asked the owner")
        assert next(o.action for o in second if o.ticket == ticket.pk).startswith("none")

    @pytest.mark.django_db
    def test_a_row_that_records_its_checkout_only_as_an_absolute_repo_path_is_read_like_any_other(
        self, tmp_path: Path
    ) -> None:
        checkout = _published_checkout(tmp_path)
        _git("-C", str(checkout), "commit", "-q", "--allow-empty", "-m", "work no remote holds")
        ticket = _stopped(_cancelled(693, source="system", state=Ticket.State.PLAN_RECORDED))
        Worktree.objects.create(ticket=ticket, overlay=_OVERLAY, repo_path=str(checkout), branch="main")

        with _forge():
            sweep()

        ticket.refresh_from_db()
        [card] = _cards(ticket)
        assert ticket.state == Ticket.State.PLAN_RECORDED
        assert "1 commit sits only in its checkout" in card.evidence["quoted"]

    @pytest.mark.django_db
    def test_sweeping_a_retired_and_a_kept_ticket_twice_adds_no_card_and_no_marker(self, tmp_path: Path) -> None:
        retired = _stopped(_ticket_on(_published_checkout(tmp_path / "clean"), 691, state=Ticket.State.PLAN_RECORDED))
        checkout = _published_checkout(tmp_path / "work")
        (checkout / "report_export.py").write_text("print('new')\n")
        kept = _stopped(_ticket_on(checkout, 692, state=Ticket.State.PLAN_RECORDED))

        with _forge():
            sweep()
            cards, markers = DeferredQuestion.objects.count(), ImplementedIssueMarker.objects.count()
            sweep()

        retired.refresh_from_db()
        assert (retired.state, kept.state) == (Ticket.State.IGNORED, Ticket.State.PLAN_RECORDED)
        assert (DeferredQuestion.objects.count(), ImplementedIssueMarker.objects.count()) == (cards, markers)
        assert (cards, markers) == (1, 1)

    @pytest.mark.django_db
    def test_a_failed_forge_read_never_retires_a_stopped_ticket(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr("teatree.started_tickets.delivery.forge_finding", forge_finding)
        ticket = _stopped(_cancelled(962, source="system", state=Ticket.State.CODED, repos=[_SLUG]))

        with (
            patch("teatree.started_tickets.evidence.get_overlay"),
            patch("teatree.started_tickets.evidence.get_code_host_for_url", side_effect=httpx.ConnectError("down")),
        ):
            sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.CODED
        assert not ImplementedIssueMarker.objects.filter(issue_url=ticket.issue_url).exists()

    @pytest.mark.django_db
    def test_an_unreadable_checkout_on_a_deleted_issue_is_read_again_never_settled(self, tmp_path: Path) -> None:
        ticket = _ticket_on(
            _published_checkout(tmp_path), 685, branch="a-branch-the-checkout-lacks", remote_missing=True
        )

        with _forge():
            sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED
        assert _active(ticket) == []
        assert _cards(ticket) == []

    @pytest.mark.django_db
    def test_a_commit_the_remote_lost_counts_as_work_only_in_the_checkout(self, tmp_path: Path) -> None:
        checkout = _published_checkout(tmp_path)
        _git("-C", str(checkout), "commit", "-q", "--allow-empty", "-m", "pushed, then deleted on the remote")
        _git("-C", str(checkout), "push", "-q", "origin", "main:feature")
        _git("--git-dir", str(tmp_path / "remote.git"), "branch", "-q", "-D", "feature")
        ticket = _ticket_on(checkout, 683, remote_missing=True)

        with _forge():
            sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED
        assert "1 commit sits only in its checkout" in _active(ticket)[0].execution_reason

    @pytest.mark.django_db
    def test_a_clean_published_checkout_lets_a_deleted_issue_ticket_retire(self, tmp_path: Path) -> None:
        ticket = _ticket_on(_published_checkout(tmp_path), 684, remote_missing=True)

        with _forge():
            sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED

    @pytest.mark.django_db
    def test_a_branch_whose_change_is_on_main_is_settled_and_its_issue_kept_from_intake(self, tmp_path: Path) -> None:
        checkout = _published_checkout(tmp_path)
        _git("-C", str(checkout), "checkout", "-q", "-b", "feature")
        _git("-C", str(checkout), "commit", "-q", "--allow-empty", "-m", "the change")
        _git("-C", str(checkout), "push", "-q", "origin", "feature")
        _git("-C", str(checkout), "checkout", "-q", "main")
        _git("-C", str(checkout), "merge", "-q", "--no-ff", "-m", "merge the change", "feature")
        _git("-C", str(checkout), "push", "-q", "origin", "main")
        _git("-C", str(checkout), "remote", "set-head", "origin", "main")
        _git("-C", str(checkout), "checkout", "-q", "feature")
        ticket = _ticket_on(checkout, 686, branch="feature")

        with _forge():
            sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED
        assert ticket.extra[delivery.SETTLED_KEY]["as"] == "landed"
        marker = ImplementedIssueMarker.objects.get(issue_url=ticket.issue_url)
        assert marker.state == ImplementedIssueMarker.State.COMPLETED

    @pytest.mark.django_db
    def test_a_stopped_ticket_whose_work_landed_on_an_open_issue_reads_waiting_and_is_settled(
        self, tmp_path: Path
    ) -> None:
        ticket = _ticket_on(_landed_checkout(tmp_path), 689, branch="feature")
        TaskAttempt.objects.filter(task__ticket=ticket).update(
            result={"cancel_source": "system", "cancel_kind": "stop"}
        )

        with _forge(issue=IssueOpenState.OPEN):
            assert report.idle_summary().tickets == ()
            [preview] = [outcome for outcome in sweep(dry_run=True) if outcome.ticket == ticket.pk]
            [live] = [outcome for outcome in sweep() if outcome.ticket == ticket.pk]

        ticket.refresh_from_db()
        assert (preview.kind, live.kind) == ("waiting", "waiting")
        assert preview.action.startswith("would settle the ticket as landed")
        assert live.action.startswith("settled the ticket as landed")
        assert ticket.state == Ticket.State.IGNORED
        assert (
            ImplementedIssueMarker.objects.get(issue_url=ticket.issue_url).state
            == ImplementedIssueMarker.State.COMPLETED
        )

    @pytest.mark.django_db
    def test_a_pushed_unmerged_branch_in_another_repository_keeps_a_landed_ticket_open(self, tmp_path: Path) -> None:
        other = _published_checkout(tmp_path / "other")
        _git("-C", str(other), "checkout", "-q", "-b", "feature")
        _git("-C", str(other), "commit", "-q", "--allow-empty", "-m", "the other half")
        _git("-C", str(other), "push", "-q", "origin", "feature")
        _git("-C", str(other), "remote", "set-head", "origin", "main")
        ticket = _ticket_on(_landed_checkout(tmp_path / "landed"), 687, branch="feature")
        _second_checkout(ticket, other, "feature")

        with _forge():
            sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.WORK_STARTED, "one landed checkout settled a ticket another still carries"
        assert delivery.SETTLED_KEY not in ticket.extra

    @pytest.mark.django_db
    def test_a_checkout_with_no_commit_of_its_own_does_not_hold_back_a_landed_ticket(self, tmp_path: Path) -> None:
        untouched = _published_checkout(tmp_path / "untouched")
        _git("-C", str(untouched), "remote", "set-head", "origin", "main")
        ticket = _ticket_on(_landed_checkout(tmp_path / "landed"), 688, branch="feature")
        _second_checkout(ticket, untouched, "main")

        with _forge():
            sweep()

        ticket.refresh_from_db()
        assert ticket.state == Ticket.State.IGNORED
        assert ticket.extra[delivery.SETTLED_KEY]["as"] == "landed"
