"""Readers of an option label still recover it when the admin's own words follow it on later lines."""

import datetime as dt
from unittest.mock import patch

import pytest
from django.utils import timezone

from teatree.core.models import DeferredQuestion, Loop
from teatree.core.review.mr_state_question import declines_the_post
from teatree.core.worktree.survivor_notice import apply_stop_answer
from teatree.loop.scanners.mr_triage_scan import MISSING_REVIEW_OPTIONS
from teatree.loop.scanners.override_lift import _marker, apply_answer

pytestmark = pytest.mark.django_db

_WORDS = "only for the nightly one"


def _answered(text: str, **fields: object) -> DeferredQuestion:
    return DeferredQuestion.objects.create(
        question="Which one?",
        answered_at=timezone.now(),
        answer_text=text,
        resolved_via=DeferredQuestion.ResolvedVia.SLACK,
        **fields,
    )


def _both(label: str) -> list[str]:
    return [label, f"{label}\n{_WORDS}"]


class TestAnsweredInSlack:
    def test_a_qualified_answer_is_found_by_its_label_and_a_longer_label_is_not(self) -> None:
        bare = _answered("Stop reminding")
        qualified = _answered(f"Stop reminding\n{_WORDS}")
        _answered("Stop reminding me later")

        assert set(DeferredQuestion.answered_by_admin(["Stop reminding"])) == {bare, qualified}


class TestAnOverrideLift:
    @pytest.mark.parametrize("answer", _both("Lift it"), ids=["bare", "qualified"])
    def test_the_label_lifts_the_override_whatever_follows_it(self, answer: str) -> None:
        set_at = timezone.now() - dt.timedelta(days=3)
        Loop.objects.create(
            name="nightly",
            script="true",
            delay_seconds=60,
            enabled=False,
            override_set_at=set_at,
            override_reason="held",
        )
        apply_answer(_answered(answer, dedupe_marker=_marker("nightly", set_at)))

        assert Loop.objects.get(name="nightly").enabled is None


class TestAReviewRequestPost:
    @pytest.mark.parametrize("answer", _both(MISSING_REVIEW_OPTIONS[0]), ids=["bare", "qualified"])
    def test_the_post_label_does_not_decline_the_send_whatever_follows_it(self, answer: str) -> None:
        assert not declines_the_post(_answered(answer))


class TestAStopAnswer:
    @pytest.mark.parametrize("answer", _both("Stop verified writers"), ids=["bare", "qualified"])
    def test_the_label_looks_up_the_writers_to_stop_whatever_follows_it(self, answer: str) -> None:
        question = _answered(answer, dedupe_marker="checkout-exit-held:0:session")

        with patch("teatree.core.worktree.survivor_notice._stop_target", return_value=None) as target:
            apply_stop_answer(question)

        target.assert_called_once()
