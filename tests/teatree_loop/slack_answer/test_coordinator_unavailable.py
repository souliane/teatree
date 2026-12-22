# test-path: cross-cutting — drives the Slack cycle through the loop, the task model and the failure taxonomy.
"""A coordinator that cannot answer an admin's message is one health signal, never a notice; the message is kept."""

import ast
import datetime as dt
from pathlib import Path

import pytest
from django.utils import timezone

from teatree.core import agent_admission as gate_mod
from teatree.core import managers_task_claim, overlay_loader
from teatree.core.admission import dispatch_mask
from teatree.core.admission.hold import AdmissionHold
from teatree.core.admission.measured_admission import Decision
from teatree.core.admission_pressure import QuotaSignal
from teatree.core.managers_admission import ADMITTED_INFLIGHT_WINDOW
from teatree.core.modelkit.question_card import internal_shorthand
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import Task, TaskAttempt
from teatree.core.models.known_issue import KnownIssue
from teatree.core.owner_dm.admin_post_contract import Rule, text_problems
from teatree.core.task_dispatch import pending_admission_reason
from teatree.credential_config import TokenKind
from teatree.credential_inventory import CredentialState, InstanceCredential
from teatree.loop.slack_answer import coordinator_unavailable as unavailable_mod
from teatree.loop.slack_answer.coordinator_unavailable import (
    MAX_LANE_ATTEMPTS,
    NOT_STARTED_AFTER,
    NOT_STARTED_REASON,
    PARKED_REASON,
    REFUSED_KIND,
    REFUSED_REASON,
    STALL_KIND,
    UNAVAILABLE_REASONS,
    WAITING_BEHIND_AN_ANSWER,
    announce_unavailable_coordinators,
)
from teatree.loop.slack_answer.cycle import SlackAnswerReport
from tests._machine_probe import PINNED_ADMISSION_SEATS
from tests.factories import TaskFactory, TicketFactory
from tests.teatree_loop.slack_answer.test_coordinator_route import RecordingBackend, _cycle, _say

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _the_instance_holds_a_login(monkeypatch: pytest.MonkeyPatch) -> None:
    login = InstanceCredential(TokenKind.OAUTH, "store", "model/subscription", CredentialState.OK)
    monkeypatch.setattr(unavailable_mod, "instance_ai_credentials", lambda: (login,))


def _owners_message() -> Task:
    backend = RecordingBackend()
    _say("are you there?", "100.0")
    _cycle(backend)
    return Task.objects.get(phase="coordinating")


def _fail(task: Task, kind: str) -> None:
    Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED, failure_kind=kind, failure_reason="x")


def _sweep(backend: RecordingBackend) -> int:
    return announce_unavailable_coordinators(lambda _overlay: backend, SlackAnswerReport())


def _unstarted() -> Task:
    task = _owners_message()
    Task.objects.filter(pk=task.pk).update(
        created_at=timezone.now() - NOT_STARTED_AFTER - dt.timedelta(minutes=1), admitted_at=None
    )
    return task


def _stalls() -> list[str]:
    return list(KnownIssue.objects.open().filter(kind=STALL_KIND).order_by("pk").values_list("summary", flat=True))


def _unstarted_signal() -> str:
    _unstarted()
    backend = RecordingBackend()
    _sweep(backend)
    assert backend.replies == []
    return _stalls()[0]


_WEEK = 7 * 24 * 3600.0


def _weekly(*, used: float, seconds_to_reset: float) -> QuotaSignal:
    return QuotaSignal(
        fresh=True,
        all_accounts_exhausted=False,
        weekly_utilization=used,
        short_utilization=0.1,
        seconds_to_weekly_reset=seconds_to_reset,
    )


class TestAStallIsAHealthSignalNeverANotice:
    @pytest.mark.parametrize("kind", sorted(UNAVAILABLE_REASONS))
    def test_a_coordinator_that_cannot_run_posts_nothing_and_records_one_signal(self, kind: str) -> None:
        task = _owners_message()
        _fail(task, kind)
        backend = RecordingBackend()

        sent = _sweep(backend)

        assert sent == 1
        assert backend.replies == []
        assert _stalls() == [f"An admin's message to the coordinator is not answered: {UNAVAILABLE_REASONS[kind]}."]

    def test_the_sweep_run_every_cycle_never_repeats_it(self) -> None:
        task = _owners_message()
        _fail(task, FailureKind.CREDENTIAL_EXHAUSTED)
        backend = RecordingBackend()

        counts = [_sweep(backend) for _ in range(10)]

        assert counts == [1] + [0] * 9
        assert len(_stalls()) == 1
        assert backend.replies == []

    def test_every_message_in_the_same_outage_is_its_own_signal(self) -> None:
        first = _owners_message()
        _fail(first, FailureKind.CREDENTIAL_EXHAUSTED)
        backend = RecordingBackend()
        _sweep(backend)
        for ts in ("200.0", "300.0"):
            later = TaskFactory(
                ticket=first.ticket,
                slack_origin={**first.slack_origin, "slack_ts": ts},
                phase="coordinating",
                status=Task.Status.FAILED,
            )
            Task.objects.filter(pk=later.pk).update(failure_kind=FailureKind.CREDENTIAL_EXHAUSTED)

        for _ in range(5):
            _sweep(backend)

        assert len(_stalls()) == 3
        assert backend.replies == []

    def test_a_message_no_model_credential_can_answer_says_so_and_blames_no_usage_window(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(unavailable_mod, "instance_ai_credentials", lambda: ())
        task = _owners_message()
        Task.objects.filter(pk=task.pk).update(not_before=timezone.now() + dt.timedelta(hours=2))

        assert _sweep(RecordingBackend()) == 1
        assert "no model credential is configured" in _stalls()[0]
        assert "usage window" not in _stalls()[0]

    def test_a_parked_usage_window_is_a_stall_too(self) -> None:
        task = _owners_message()
        Task.objects.filter(pk=task.pk).update(not_before=timezone.now() + dt.timedelta(hours=2))

        assert _sweep(RecordingBackend()) == 1
        assert "usage window" in _stalls()[0]

    def test_the_signal_resolves_once_the_message_is_answered(self) -> None:
        task = _owners_message()
        _fail(task, FailureKind.OUTAGE)
        _sweep(RecordingBackend())
        TaskFactory(
            ticket=task.ticket, slack_origin=task.slack_origin, phase="coordinating", status=Task.Status.COMPLETED
        )

        _sweep(RecordingBackend())

        assert _stalls() == []


class TestSilenceOtherwise:
    @pytest.mark.parametrize(
        "kind", [FailureKind.RESULT_ERROR, FailureKind.AGENT_ABANDONED, FailureKind.CANCELLED, FailureKind.PLAN_MISSING]
    )
    def test_a_failure_that_is_not_the_model_being_unavailable_is_no_stall(self, kind: str) -> None:
        task = _owners_message()
        _fail(task, kind)

        assert _sweep(RecordingBackend()) == 0
        assert _stalls() == []

    def test_a_healthy_coordinator_is_no_stall(self) -> None:
        _owners_message()

        assert _sweep(RecordingBackend()) == 0
        assert _stalls() == []

    def test_an_old_failure_is_not_signalled_now(self) -> None:
        task = _owners_message()
        _fail(task, FailureKind.OUTAGE)
        Task.objects.filter(pk=task.pk).update(created_at=timezone.now() - dt.timedelta(days=3))

        assert _sweep(RecordingBackend()) == 0

    def test_every_reason_names_a_real_failure_kind(self) -> None:
        assert set(UNAVAILABLE_REASONS) <= set(FailureKind.values)


class TestANewOutageAfterARecoveryIsSignalledAgain:
    def test_a_completed_answer_in_between_clears_the_outage(self) -> None:
        task = _owners_message()
        _fail(task, FailureKind.OUTAGE)
        _sweep(RecordingBackend())
        later = TaskFactory(
            ticket=task.ticket, slack_origin=task.slack_origin, phase="coordinating", status=Task.Status.COMPLETED
        )
        later_failure = TaskFactory(
            ticket=task.ticket, slack_origin=task.slack_origin, phase="coordinating", status=Task.Status.FAILED
        )
        Task.objects.filter(pk=later_failure.pk).update(failure_kind=FailureKind.OUTAGE)

        assert _sweep(RecordingBackend()) == 1

        assert later.pk < later_failure.pk
        assert len(_stalls()) == 1


class TestTheOwnersMessageIsKept:
    def test_a_failed_task_that_nothing_reopens_is_queued_again_for_when_the_lane_returns(self) -> None:
        task = _owners_message()
        _fail(task, FailureKind.CREDENTIAL_EXHAUSTED)

        _sweep(RecordingBackend())

        task.refresh_from_db()
        assert task.status == Task.Status.PENDING
        assert task.not_before is not None
        assert task.not_before > timezone.now()

    def test_an_outage_the_recovery_sweep_already_retries_is_left_to_it(self) -> None:
        task = _owners_message()
        _fail(task, FailureKind.OUTAGE)

        _sweep(RecordingBackend())

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    def test_the_retry_is_bounded(self) -> None:
        task = _owners_message()
        for _ in range(MAX_LANE_ATTEMPTS):
            TaskAttempt.objects.create(task=task, exit_code=1, error="credential exhausted")
        _fail(task, FailureKind.CREDENTIAL_EXHAUSTED)

        _sweep(RecordingBackend())

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED


class TestTheCycleRunsTheSweep:
    def test_the_cycle_counts_the_stall_and_posts_nothing(self) -> None:
        task = _owners_message()
        _fail(task, FailureKind.CREDENTIAL_EXHAUSTED)
        backend = RecordingBackend()

        report = _cycle(backend)

        assert report.unavailable == 1
        assert backend.replies == []


class TestACoordinatorThatNeverStartsIsAStallToo:
    def test_a_task_nobody_picked_up_is_one_signal(self) -> None:
        task = _owners_message()
        Task.objects.filter(pk=task.pk).update(
            created_at=timezone.now() - NOT_STARTED_AFTER - dt.timedelta(minutes=1), admitted_at=None
        )
        backend = RecordingBackend()

        for _ in range(5):
            _sweep(backend)

        assert backend.replies == []
        assert len(_stalls()) == 1
        assert "has not started" in _stalls()[0]

    def test_a_task_still_inside_the_grace_is_no_stall(self) -> None:
        _owners_message()

        assert _sweep(RecordingBackend()) == 0

    def test_two_minutes_without_a_start_is_enough_for_the_signal(self) -> None:
        task = _owners_message()
        Task.objects.filter(pk=task.pk).update(created_at=timezone.now() - dt.timedelta(minutes=3), admitted_at=None)

        assert _sweep(RecordingBackend()) == 1

    def test_a_task_holding_a_live_seat_is_starting_not_stuck(self) -> None:
        task = _owners_message()
        Task.objects.filter(pk=task.pk).update(
            created_at=timezone.now() - NOT_STARTED_AFTER - dt.timedelta(minutes=1), admitted_at=timezone.now()
        )

        assert _sweep(RecordingBackend()) == 0

    def test_a_task_whose_seat_lapsed_is_stuck_and_is_not_said_to_have_a_seat(self) -> None:
        task = _owners_message()
        lapsed = timezone.now() - ADMITTED_INFLIGHT_WINDOW - dt.timedelta(minutes=1)
        Task.objects.filter(pk=task.pk).update(created_at=lapsed - dt.timedelta(minutes=1), admitted_at=lapsed)

        assert _sweep(RecordingBackend()) == 1
        assert NOT_STARTED_REASON in _stalls()[0]
        assert "it has its seat" not in _stalls()[0]

    def test_a_task_still_seated_after_a_long_wait_is_said_to_wait_for_the_coordinator_worker(self) -> None:
        task = _owners_message()
        Task.objects.filter(pk=task.pk).update(
            created_at=timezone.now() - WAITING_BEHIND_AN_ANSWER - dt.timedelta(minutes=1), admitted_at=timezone.now()
        )

        assert _sweep(RecordingBackend()) == 1
        assert "it has its seat and waits for the coordinator worker" in _stalls()[0]

    def test_a_message_waiting_while_an_earlier_one_is_being_answered_is_no_stall(self) -> None:
        running = _owners_message()
        Task.objects.filter(pk=running.pk).update(
            status=Task.Status.CLAIMED,
            claimed_at=timezone.now(),
            lease_expires_at=timezone.now() + dt.timedelta(minutes=5),
        )
        waiting = TaskFactory(
            ticket=running.ticket, slack_origin={**running.slack_origin, "slack_ts": "200.0"}, phase="coordinating"
        )
        Task.objects.filter(pk=waiting.pk).update(
            created_at=timezone.now() - NOT_STARTED_AFTER - dt.timedelta(minutes=1), admitted_at=None
        )

        assert _sweep(RecordingBackend()) == 0

    def test_a_message_kept_waiting_too_long_behind_a_running_answer_is_a_stall(self) -> None:
        running = _owners_message()
        Task.objects.filter(pk=running.pk).update(
            status=Task.Status.CLAIMED,
            claimed_at=timezone.now(),
            lease_expires_at=timezone.now() + dt.timedelta(minutes=5),
        )
        waiting = TaskFactory(
            ticket=running.ticket, slack_origin={**running.slack_origin, "slack_ts": "200.0"}, phase="coordinating"
        )
        Task.objects.filter(pk=waiting.pk).update(
            created_at=timezone.now() - WAITING_BEHIND_AN_ANSWER - dt.timedelta(minutes=1), admitted_at=None
        )

        assert _sweep(RecordingBackend()) == 1
        assert KnownIssue.objects.open().get(kind=STALL_KIND).fingerprint == f"{STALL_KIND}:{waiting.pk}"

    def test_a_task_a_worker_has_claimed_is_not_an_unstarted_one(self) -> None:
        task = _owners_message()
        Task.objects.filter(pk=task.pk).update(
            created_at=timezone.now() - NOT_STARTED_AFTER - dt.timedelta(hours=1),
            status=Task.Status.CLAIMED,
            claimed_at=timezone.now(),
        )

        assert _sweep(RecordingBackend()) == 0


class TestAReplyTheChecksRefusedIsAStall:
    def test_a_run_whose_reply_was_refused_posts_nothing_and_records_one_signal(self) -> None:
        task = _owners_message()
        _fail(task, FailureKind.RESULT_SCHEMA_INVALID)
        backend = RecordingBackend()

        assert _sweep(backend) == 1
        assert backend.replies == []
        assert _stalls() == [f"An admin's message to the coordinator is not answered: {REFUSED_REASON}."]

    def test_the_kind_it_reports_is_the_refused_envelope_kind(self) -> None:
        assert REFUSED_KIND == FailureKind.RESULT_SCHEMA_INVALID

    def test_the_message_is_not_run_again_by_the_signal(self) -> None:
        task = _owners_message()
        _fail(task, FailureKind.RESULT_SCHEMA_INVALID)

        _sweep(RecordingBackend())

        task.refresh_from_db()
        assert task.status == Task.Status.FAILED

    def test_a_refused_envelope_of_another_phase_is_no_stall_here(self) -> None:
        task = _owners_message()
        other = TaskFactory(ticket=task.ticket, phase="coding", status=Task.Status.FAILED)
        Task.objects.filter(pk=other.pk).update(failure_kind=FailureKind.RESULT_SCHEMA_INVALID)

        assert _sweep(RecordingBackend()) == 0


class TestTheNotStartedSignalSaysWhatItWaitsFor:
    def test_a_message_behind_an_earlier_answer_says_that_one_is_still_being_answered(self) -> None:
        first = _owners_message()
        Task.objects.filter(pk=first.pk).update(status=Task.Status.CLAIMED, claimed_at=timezone.now())
        second = TaskFactory(
            ticket=first.ticket,
            slack_origin={**first.slack_origin, "slack_ts": "200.0"},
            phase="coordinating",
            status=Task.Status.PENDING,
        )
        Task.objects.filter(pk=second.pk).update(
            created_at=timezone.now() - WAITING_BEHIND_AN_ANSWER - dt.timedelta(minutes=1), admitted_at=None
        )

        _sweep(RecordingBackend())

        assert "an earlier message of the same conversation is still being answered" in _stalls()[0]
        assert "no worker has picked up" not in _stalls()[0]

    def test_a_message_behind_an_answer_in_another_conversation_says_so(self) -> None:
        first = _owners_message()
        Task.objects.filter(pk=first.pk).update(status=Task.Status.CLAIMED, claimed_at=timezone.now())
        other = TaskFactory(
            ticket=TicketFactory(overlay=first.ticket.overlay),
            slack_origin={**first.slack_origin, "channel": "D2", "slack_ts": "300.0"},
            phase="coordinating",
            status=Task.Status.PENDING,
        )
        Task.objects.filter(pk=other.pk).update(
            created_at=timezone.now() - WAITING_BEHIND_AN_ANSWER - dt.timedelta(minutes=1), admitted_at=None
        )

        _sweep(RecordingBackend())

        assert "an answer in another conversation is still being written" in _stalls()[0]
        assert "same conversation" not in _stalls()[0]


class TestAHoldIsReadFromWhereItComesFromNeverFromItsWording:
    @pytest.mark.parametrize(
        ("quota", "refusal"),
        [
            (_weekly(used=1.0, seconds_to_reset=_WEEK / 2), "weekly window spent"),
            (_weekly(used=0.95, seconds_to_reset=_WEEK), "weekly burn outruns the reset"),
        ],
    )
    def test_a_weekly_usage_hold_is_told_as_a_used_up_usage_window(
        self, quota: QuotaSignal, refusal: str, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(gate_mod, "read_quota_signal", lambda: quota)
        # No overlay stands the token brakes down: the quota signal reaches the guard.
        monkeypatch.setattr(overlay_loader, "get_all_overlays", dict)

        text = _unstarted_signal()
        assert refusal in (pending_admission_reason("coordinating") or "")
        assert PARKED_REASON in text
        assert NOT_STARTED_REASON not in text
        assert refusal not in text

    def test_a_worker_going_away_is_a_restart(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(managers_task_claim, "worker_is_quiescing", lambda: True)

        assert "the factory is restarting for an update" in _unstarted_signal()

    def test_a_claim_block_that_is_no_restart_is_a_pause(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(dispatch_mask, "claim_admission_block_reason", lambda: "the active preset admits no loop")

        text = _unstarted_signal()

        assert "the factory is paused" in text
        assert "preset" not in text

    def test_a_machine_in_peril_does_not_hold_an_admins_message(self, monkeypatch: pytest.MonkeyPatch) -> None:
        peril = Decision(PINNED_ADMISSION_SEATS, "peril: memory", PINNED_ADMISSION_SEATS, hold=True, inputs={})
        monkeypatch.setattr(gate_mod, "read_capacity", lambda _running: peril)

        text = _unstarted_signal()

        assert "the machine is short of memory or disk" not in text
        assert "no worker has picked up the message" in text

    def test_a_probe_that_cannot_be_read_is_told_as_such(self, monkeypatch: pytest.MonkeyPatch) -> None:
        def unreadable(_running: int) -> Decision:
            raise OSError

        monkeypatch.setattr(gate_mod, "read_capacity", unreadable)

        assert "could not measure its own load" in _unstarted_signal()

    @pytest.mark.parametrize("hold", list(AdmissionHold))
    def test_every_source_has_plain_words_and_only_a_token_hold_blocks_the_model_lane(
        self, hold: AdmissionHold, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        asked: list[str] = []
        monkeypatch.setattr(unavailable_mod, "owner_message_hold", lambda: hold)
        monkeypatch.setattr(unavailable_mod, "quick_answer", lambda _task, why, **_kwargs: asked.append(why))

        text = _unstarted_signal()

        assert NOT_STARTED_REASON not in text
        assert internal_shorthand(text) == []
        assert bool(asked) is (hold is AdmissionHold.TOKENS)


_SLACK_ANSWER = Path(unavailable_mod.__file__).parent


def _chatter_in(source: str) -> list[str]:
    return [
        node.value
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and any(problem.rule is Rule.NO_CHATTER for problem in text_problems(node.value))
    ]


class TestNoStallNoticeIsWrittenForAnAdmin:
    def test_no_module_of_the_answer_cycle_holds_a_stall_or_holding_text(self) -> None:
        found = {
            path.name: chatter
            for path in sorted(_SLACK_ANSWER.glob("*.py"))
            if (chatter := _chatter_in(path.read_text(encoding="utf-8")))
        }

        assert found == {}

    def test_the_old_notice_is_what_the_pin_catches(self) -> None:
        planted = "NOTICE = \"I can't answer right now: {why}. Your message is saved and I'll answer it soon.\"\n"

        assert _chatter_in(planted) != []
