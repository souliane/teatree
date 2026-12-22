# test-path: cross-cutting — drives the Slack cycle's notice sweep through the one-shot seam it falls back to.
"""When the model lane blocks the coordinator, the owner gets a labelled tool-less answer, once per message."""

import datetime as dt
from dataclasses import dataclass, field
from unittest.mock import Mock

import pytest
from django.utils import timezone

from teatree.agents.one_shot import OneShotSpec
from teatree.backends.slack.voice_classifier import SlackVoiceMismatchError
from teatree.core.admission.hold import AdmissionHold
from teatree.core.modelkit.task_failure_taxonomy import FailureKind
from teatree.core.models import Task
from teatree.core.models.known_issue import KnownIssue
from teatree.loop.slack_answer import coordinator_quick_answer as quick_mod
from teatree.loop.slack_answer import coordinator_unavailable as unavailable_mod
from teatree.loop.slack_answer.coordinator_quick_answer import QUICK_ANSWER_TIMEOUT_SECONDS
from teatree.loop.slack_answer.coordinator_unavailable import (
    MAX_QUICK_ANSWER_ATTEMPTS,
    NOT_STARTED_AFTER,
    STALL_KIND,
    announce_unavailable_coordinators,
)
from teatree.loop.slack_answer.cycle import SlackAnswerReport
from tests.teatree_loop.slack_answer.test_coordinator_route import RecordingBackend, _cycle, _say

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db

_ANSWER = "The two tasks of ticket 865 are waiting for a seat; nothing else is wrong."


@dataclass
class _OneShot:
    answer: str | None = _ANSWER
    calls: list[tuple[str, OneShotSpec]] = field(default_factory=list)

    def __call__(self, prompt: str, spec: OneShotSpec, *, harness: object = None) -> str | None:
        del harness
        self.calls.append((prompt, spec))
        return self.answer


@pytest.fixture
def one_shot(monkeypatch: pytest.MonkeyPatch) -> _OneShot:
    fake = _OneShot()
    monkeypatch.setattr(quick_mod, "run_one_shot", fake)
    monkeypatch.setattr(quick_mod, "resolve_harness", Mock(return_value=object()))
    monkeypatch.setattr(quick_mod, "conversation_context_lines", lambda _task: ("Slack thread:", "earlier line"))
    return fake


def _blocked_message(kind: str = FailureKind.CREDENTIAL_EXHAUSTED) -> Task:
    _say("isn't this a bit verbose?", "100.0")
    _cycle(RecordingBackend())
    task = Task.objects.get(phase="coordinating")
    Task.objects.filter(pk=task.pk).update(status=Task.Status.FAILED, failure_kind=kind, failure_reason="x")
    return task


def _sweep(backend: RecordingBackend) -> int:
    return announce_unavailable_coordinators(lambda _overlay: backend, SlackAnswerReport())


def _stalled() -> bool:
    return KnownIssue.objects.open().filter(kind=STALL_KIND).exists()


@dataclass
class _FlakyBackend(RecordingBackend):
    refusals: int = 1

    def post_reply(self, *, channel: str, ts: str, text: str) -> dict[str, object]:
        if self.refusals:
            self.refusals -= 1
            return {"ok": False, "error": "ratelimited"}
        return super().post_reply(channel=channel, ts=ts, text=text)


class TestTheOwnerGetsAQuickAnswerWhenTheModelLaneBlocksHisCoordinator:
    @pytest.mark.parametrize("kind", [FailureKind.CREDENTIAL_EXHAUSTED, FailureKind.CREDENTIAL_MISSING])
    def test_the_reply_is_a_labelled_answer_built_from_his_message_and_the_thread(
        self, one_shot: _OneShot, kind: str
    ) -> None:
        _blocked_message(kind)
        backend = RecordingBackend()

        assert _sweep(backend) == 1

        text = backend.replies[0][2]
        assert text.startswith("Quick answer without tools")
        assert "takes no action" in text
        assert text.endswith(_ANSWER)
        prompt, _spec = one_shot.calls[0]
        assert "isn't this a bit verbose?" in prompt
        assert "earlier line" in prompt

    def test_the_turn_is_a_single_tool_less_answer(self, one_shot: _OneShot) -> None:
        _blocked_message()

        _sweep(RecordingBackend())

        _prompt, spec = one_shot.calls[0]
        assert spec.max_turns == 1
        assert "cannot act" in spec.system_prompt

    def test_the_owners_message_is_read_on_the_balanced_tier(self, one_shot: _OneShot) -> None:
        _blocked_message()

        _sweep(RecordingBackend())

        assert [spec.tier for _prompt, spec in one_shot.calls] == ["balanced"]

    def test_it_is_asked_once_per_message_and_a_refused_post_reuses_the_cached_answer(self, one_shot: _OneShot) -> None:
        _blocked_message()
        backend = _FlakyBackend()

        for _ in range(4):
            _sweep(backend)

        assert len(one_shot.calls) == 1
        assert len(backend.replies) == 1
        assert backend.replies[0][2].endswith(_ANSWER)


@dataclass
class _VoiceCheckedBackend(RecordingBackend):
    refused: list[str] = field(default_factory=list)

    def post_reply(self, *, channel: str, ts: str, text: str) -> dict[str, object]:
        if text.endswith(_ANSWER):
            self.refused.append(text)
            raise SlackVoiceMismatchError(text)
        return super().post_reply(channel=channel, ts=ts, text=text)


class TestAnAnswerTheChecksRefuseLeavesOnlyTheHealthSignal:
    def test_the_refused_text_is_never_retried_and_nothing_else_is_posted(self, one_shot: _OneShot) -> None:
        _blocked_message()
        backend = _VoiceCheckedBackend()

        for _ in range(MAX_QUICK_ANSWER_ATTEMPTS):
            _sweep(backend)

        assert len(backend.refused) == 1
        assert len(one_shot.calls) == 1
        assert backend.replies == []
        assert _stalled()


class TestAMessageHeldByUsedUpTokensGetsAQuickAnswerToo:
    def test_a_message_that_never_started_under_a_token_hold_is_answered_without_tools(
        self, one_shot: _OneShot, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        _say("isn't this a bit verbose?", "100.0")
        _cycle(RecordingBackend())
        Task.objects.filter(phase="coordinating").update(
            created_at=timezone.now() - NOT_STARTED_AFTER - dt.timedelta(minutes=1), admitted_at=None
        )
        monkeypatch.setattr(unavailable_mod, "owner_message_hold", lambda: AdmissionHold.TOKENS)
        backend = RecordingBackend()

        assert _sweep(backend) == 1

        assert backend.replies[0][2].endswith(_ANSWER)
        assert len(one_shot.calls) == 1


class TestAModelCallKilledMidTickNeverEndsInSilence:
    def test_the_model_is_asked_once_and_the_next_pass_records_the_stall(
        self, one_shot: _OneShot, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def killed(prompt: str, spec: OneShotSpec, *, harness: object = None) -> str | None:
            one_shot(prompt, spec, harness=harness)
            raise SystemExit(1)

        monkeypatch.setattr(quick_mod, "run_one_shot", killed)
        _blocked_message()
        with pytest.raises(SystemExit):
            _sweep(RecordingBackend())
        backend = RecordingBackend()

        assert _sweep(backend) == 1

        assert len(one_shot.calls) == 1
        assert backend.replies == []
        assert _stalled()

    def test_an_answer_that_slack_keeps_refusing_stops_after_a_few_attempts(self, one_shot: _OneShot) -> None:
        _blocked_message()
        backend = _FlakyBackend(refusals=MAX_QUICK_ANSWER_ATTEMPTS + 2)

        for _ in range(MAX_QUICK_ANSWER_ATTEMPTS + 2):
            _sweep(backend)

        assert backend.refusals == 2
        assert len(one_shot.calls) == 1


class TestOnePassSpendsABoundedTimeOnQuickAnswers:
    def test_a_message_waits_for_the_next_pass_once_the_time_is_spent(
        self, one_shot: _OneShot, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        task = _blocked_message()
        backend = RecordingBackend()
        with monkeypatch.context() as spent:
            spent.setattr(unavailable_mod, "QUICK_ANSWER_TIMEOUT_SECONDS", 1.0)
            assert _sweep(backend) == 0
        task.ticket.refresh_from_db()

        assert one_shot.calls == []
        assert backend.replies == []
        assert not task.ticket.extra.get(unavailable_mod.RECORD_KEY)
        assert _sweep(backend) == 1
        assert backend.replies[0][2].endswith(_ANSWER)

    def test_each_turn_gets_only_the_time_the_pass_has_left(self, monkeypatch: pytest.MonkeyPatch) -> None:
        task = _blocked_message()
        given: list[float] = []
        clock = iter([0.0, 10.0, 10.0, 12.0])
        monkeypatch.setattr(unavailable_mod, "monotonic", lambda: next(clock))
        monkeypatch.setattr(
            unavailable_mod, "quick_answer", lambda _task, _why, *, timeout_seconds: given.append(timeout_seconds)
        )
        quick_answers = unavailable_mod._QuickAnswerTime()

        quick_answers.ask(task, "why")
        quick_answers.ask(task, "why")

        assert given == [QUICK_ANSWER_TIMEOUT_SECONDS, QUICK_ANSWER_TIMEOUT_SECONDS - 10.0]
        assert quick_answers.left() == pytest.approx(QUICK_ANSWER_TIMEOUT_SECONDS - 12.0)


class TestNoHarnessLeavesOnlyTheHealthSignal:
    def test_no_answer_from_any_harness_posts_nothing(self, one_shot: _OneShot) -> None:
        one_shot.answer = None
        _blocked_message()
        backend = RecordingBackend()

        _sweep(backend)

        assert backend.replies == []
        assert _stalled()

    def test_a_failure_the_model_lane_did_not_cause_never_asks_a_model(self, one_shot: _OneShot) -> None:
        _blocked_message(FailureKind.CLI_TOO_OLD_FOR_MODEL)
        backend = RecordingBackend()

        _sweep(backend)

        assert one_shot.calls == []
        assert backend.replies == []
        assert _stalled()
