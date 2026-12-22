import json
import re
from datetime import timedelta

import pytest
from django.db.models import QuerySet
from django.utils import timezone

from teatree.agents.attempt_recorder import record_result_envelope
from teatree.core.models import DeferredQuestion, Task, TaskAttempt
from teatree.core.models.blocked_work import CHASE_AFTER
from teatree.core.models.per_head_claim import MAX_DISPATCH_ATTEMPTS
from teatree.merge_critic.critic_retry import PARKED_REARM_DELAY
from tests._fake_gitlab_merge_request import HEAD
from tests._merge_chain_fixtures import CRITIC, merge_verdict
from tests.teatree_forge_writer.test_own_mr_merge import _FACTORY_MR, _TicketedFactoryHarness

pytestmark = pytest.mark.usefixtures("factory_scene")

_OLD_HEAD = "a" * 40
_OLD_FINDING = f"{_OLD_HEAD}:cleanliness:0"
_REFUSED = "factory_followup.critic_refused"
_ARMED = "factory_followup.critic_armed"
_PARKED = "factory_followup.critic_parked"
_CRASH = (
    'Traceback (most recent call last):\n  File "critic_verdict.py", line 163, in record\n'
    "django.db.utils.OperationalError: canceling statement due to lock timeout"
)
_UNCITED_VERDICT = {
    "grader_identity": CRITIC,
    "items": [
        {"slug": "test_value", "status": "pass", "citation": "tests/t.py::test_x"},
        {"slug": "cleanliness", "status": "pass", "citation": "x.py:3"},
    ],
}


class _RefusedCritic(_TicketedFactoryHarness):
    def setUp(self) -> None:
        super().setUp()
        merge_verdict(self.ticket, _OLD_HEAD, test_value="tests/t.py::test_x", cleanliness="FAIL: x.py:3 smuggled Any")

    def critic_tasks(self) -> QuerySet[Task]:
        return Task.objects.filter(ticket=self.ticket, phase="critic_reviewing").order_by("pk")

    def refused_cards(self) -> QuerySet[DeferredQuestion]:
        return DeferredQuestion.objects.filter(dedupe_marker__startswith="critic-refused:").order_by("pk")

    def newest_critic_task(self) -> Task:
        return self.critic_tasks().last()  # ty: ignore[invalid-return-type]

    def refuse_recordings(self, count: int = MAX_DISPATCH_ATTEMPTS) -> None:
        for _ in range(count):
            task = self.newest_critic_task()
            task.claim(claimed_by="loop-slot")
            attempt = record_result_envelope(
                task, {"summary": "judged both items", "critic_verdict": _UNCITED_VERDICT}, phase="critic_reviewing"
            )
            assert "previous findings need a cited fixed/not_fixed resolution" in attempt.error

    def fail_the_critic_on_its_last_attempt(self, error: str) -> None:
        task = self.newest_critic_task()
        task.claim(claimed_by="loop-slot")
        TaskAttempt.objects.create(task=task, exit_code=1, error=error)
        task.fail_claimed(reason=error)
        self.critics().update(attempts=MAX_DISPATCH_ATTEMPTS)

    def critics(self) -> QuerySet:
        return self._critics()

    def let_the_parked_delay_pass(self) -> None:
        self.critics().update(deadline=timezone.now() - PARKED_REARM_DELAY - timedelta(minutes=1))

    def refuse_and_wait_out_the_parked_delay(self) -> None:
        assert self._scan() == [_ARMED]
        self.refuse_recordings()
        self.let_the_parked_delay_pass()

    def answer(self, text: str, *, via: str = DeferredQuestion.ResolvedVia.SLACK) -> None:
        DeferredQuestion.objects.filter(pk=self.refused_cards().last().pk).update(
            answered_at=timezone.now(), answer_text=text, resolved_via=via
        )


class TestThreeRefusedRecordingsAtOneHeadAskTheOwnerOnce(_RefusedCritic):
    def test_the_scan_asks_one_question_and_arms_no_critic_after_the_parked_delay(self) -> None:
        self.refuse_and_wait_out_the_parked_delay()

        assert self._scan() == [_REFUSED]
        assert self._scan() == [_REFUSED]

        assert self.refused_cards().count() == 1
        assert self.critic_tasks().count() == MAX_DISPATCH_ATTEMPTS
        assert not self._coding_tasks().exists()

    def test_the_card_asks_in_plain_words_and_every_reply_goes_on(self) -> None:
        self.refuse_and_wait_out_the_parked_delay()
        self._scan()

        card = self.refused_cards().get()

        assert card.question.endswith("?")
        assert len(re.sub(r"<[^|>]+\|([^>]*)>", r"\1", card.question)) <= 160
        assert card.dedupe_marker.startswith("critic-refused:")
        assert len(card.dedupe_marker) < 64
        assert [option["label"] for option in json.loads(card.options_json)] == ["Run it again", "Not now"]
        assert "bump this card until you answer" in card.evidence["if_unanswered"]

    def test_the_status_note_says_the_critic_was_refused_and_the_owner_is_asked(self) -> None:
        self.refuse_and_wait_out_the_parked_delay()
        self._scan()

        row = next(
            line
            for line in str(self.merge_requests[_FACTORY_MR].gate_notes[0]["body"]).splitlines()
            if line.startswith("- merge critic")
        )

        assert row.startswith("- merge critic: missing")
        assert f"refused {MAX_DISPATCH_ATTEMPTS} times at {HEAD[:8]}" in row
        assert "the owner is asked" in row


class TestEitherRefusalWordingAsksTheOwner(_RefusedCritic):
    def test_a_refusal_the_gate_words_as_a_recording_refusal_asks_like_an_evidence_refusal(self) -> None:
        assert self._scan() == [_ARMED]
        self.fail_the_critic_on_its_last_attempt("critic verdict recording refused: grader is the maker")

        assert self._scan() == [_REFUSED]

        assert self.refused_cards().count() == 1


class TestTheOwnersAnswerDecidesWhatHappensNext(_RefusedCritic):
    def test_run_it_again_arms_exactly_one_critic_whose_brief_carries_the_demanded_ids(self) -> None:
        self.refuse_and_wait_out_the_parked_delay()
        self._scan()
        self.answer("Run it again")

        assert self._scan() == [_ARMED]
        assert self._scan() == ["factory_followup.critic_running"]

        assert self.critic_tasks().count() == MAX_DISPATCH_ATTEMPTS + 1
        assert _OLD_FINDING in self.newest_critic_task().execution_reason

    def test_a_refusal_a_typed_reply_and_a_non_admin_answer_arm_no_critic_and_the_card_returns_after_a_day(
        self,
    ) -> None:
        self.refuse_and_wait_out_the_parked_delay()
        self._scan()
        for text, via in (
            ("Not now", DeferredQuestion.ResolvedVia.SLACK),
            ("no, do not spend more", DeferredQuestion.ResolvedVia.SLACK),
            ("Run it again", DeferredQuestion.ResolvedVia.AGENT),
        ):
            with self.subTest(text=text, via=via):
                self.answer(text, via=via)

                assert self._scan() == [_REFUSED]
                assert self.critic_tasks().count() == MAX_DISPATCH_ATTEMPTS

                DeferredQuestion.objects.filter(pk=self.refused_cards().last().pk).update(
                    answered_at=timezone.now() - CHASE_AFTER - timedelta(minutes=1)
                )
                assert self._scan() == [_REFUSED]
                assert self.refused_cards().last().answered_at is None

    def test_a_card_dismissed_a_day_ago_is_asked_again_and_arms_nothing(self) -> None:
        self.refuse_and_wait_out_the_parked_delay()
        self._scan()
        self.refused_cards().update(dismissed_at=timezone.now(), dismissed_reason="not needed")

        assert self._scan() == [_REFUSED]
        assert self.refused_cards().count() == 1

        self.refused_cards().update(dismissed_at=timezone.now() - CHASE_AFTER - timedelta(minutes=1))

        assert self._scan() == [_REFUSED]
        assert self.refused_cards().count() == 2
        assert self.critic_tasks().count() == MAX_DISPATCH_ATTEMPTS

    def test_run_it_again_opens_one_fresh_window_of_three_attempts_and_a_second_card(self) -> None:
        self.refuse_and_wait_out_the_parked_delay()
        self._scan()
        self.answer("Run it again")
        assert self._scan() == [_ARMED]
        self.refuse_recordings(MAX_DISPATCH_ATTEMPTS)
        self.let_the_parked_delay_pass()

        assert self._scan() == [_REFUSED]
        assert self._scan() == [_REFUSED]

        assert self.refused_cards().count() == 2


class TestACriticThatCrashedIsStillReArmed(_RefusedCritic):
    def test_attempts_spent_by_crashing_are_parked_and_re_armed_after_the_delay(self) -> None:
        assert self._scan() == [_ARMED]
        self.fail_the_critic_on_its_last_attempt(_CRASH)

        assert self._scan() == [_PARKED]
        self.let_the_parked_delay_pass()

        assert self._scan() == [_ARMED]
        assert not self.refused_cards().exists()
        assert self.critic_tasks().count() == 2

    def test_a_refusal_followed_by_a_crash_is_a_crash(self) -> None:
        self.refuse_and_wait_out_the_parked_delay()
        task = self.newest_critic_task()
        TaskAttempt.objects.create(task=task, exit_code=1, error=_CRASH)
        self.let_the_parked_delay_pass()

        assert self._scan() == [_ARMED]

        assert not self.refused_cards().exists()
