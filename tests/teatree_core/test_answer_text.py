import pytest
from django.utils import timezone

from teatree.core.modelkit.answer_text import option_label, owner_words
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.question_text import picked_answer

pytestmark = pytest.mark.django_db

_LABELS = ("Keep it", "Lift it")


class TestAnswerText:
    @pytest.mark.parametrize(
        ("reply", "stored", "words"),
        [
            ("Keep it: only until Friday", "Keep it\nonly until Friday", "only until Friday"),
            ("  lift IT:only this job ", "Lift it\nonly this job", "only this job"),
            ("Keep it:", "Keep it", ""),
        ],
    )
    def test_a_reply_led_by_a_label_and_a_colon_is_stored_so_the_label_reads_back_and_the_words_survive(
        self, reply: str, stored: str, words: str
    ) -> None:
        assert picked_answer(_LABELS, reply) == stored
        assert option_label(stored) in _LABELS
        assert owner_words(stored) == words

    def test_slack_answer_queries_match_the_label_and_preserve_the_owner_channel(self) -> None:
        answers = ("Keep it", "Keep it\nonly until Friday", "Keep it all", "keep it", "Lift it\nonly this job")
        rows = [
            DeferredQuestion.objects.create(
                question=f"Which option for case {index}?",
                answer_text=answer,
                answered_at=timezone.now(),
                resolved_via=DeferredQuestion.ResolvedVia.SLACK,
            )
            for index, answer in enumerate(answers)
        ]
        DeferredQuestion.objects.create(
            question="A policy answer",
            answer_text="Keep it\nonly until Friday",
            answered_at=timezone.now(),
            resolved_via=DeferredQuestion.ResolvedVia.POLICY,
        )
        DeferredQuestion.objects.create(question="An unanswered card", answer_text="Keep it")

        assert set(DeferredQuestion.answered_by_admin(("Keep it", "Lift it")).values_list("pk", flat=True)) == {
            rows[0].pk,
            rows[1].pk,
            rows[4].pk,
        }
        assert not DeferredQuestion.answered_by_admin(())
