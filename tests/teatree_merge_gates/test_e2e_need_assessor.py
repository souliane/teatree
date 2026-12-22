"""Only a confident no lifts the e2e requirement; every failure is recorded as visible."""

import json
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest
from django.test import TestCase

from teatree.agents import one_shot
from teatree.agents.decision import Kind, Writer
from teatree.agents.judge import judge
from teatree.agents.one_shot import OneShotError
from teatree.merge_gates import e2e_need_assessor
from teatree.merge_gates.e2e_need_assessor import MAX_DIFF_CHARS, assess, changes_prompt, need_question
from tests._decision_model_kit import DecisionModelStub, choosing, recorded_rows, trusted

CHANGES = {"apps/x/src/app/trim.guard.ts": "-  return value\n+  return value.trim()\n"}


def _answering(text: str | None):
    return lambda _prompt: (text, "model-x")


def test_a_confident_no_settles_the_change_as_not_visible() -> None:
    raw = json.dumps({"visible": "no", "confident": True, "reason": "a rename"})
    result = assess(CHANGES, ask=_answering(raw))
    assert (result.visible, result.confident, result.settles_as_no, result.model) == (False, True, True, "model-x")


@pytest.mark.parametrize(
    "raw",
    [
        json.dumps({"visible": "no", "confident": False, "reason": "unsure"}),
        json.dumps({"visible": "yes", "confident": True, "reason": "a validator"}),
        json.dumps({"visible": "no", "confident": "yes", "reason": "not a boolean"}),
        json.dumps({"visible": "maybe", "confident": True}),
        "not json at all",
        "",
        None,
    ],
)
def test_every_answer_but_a_confident_no_keeps_e2e_required(raw: str | None) -> None:
    assert assess(CHANGES, ask=_answering(raw)).settles_as_no is False


def test_a_failed_turn_is_recorded_as_visible_and_unsure() -> None:
    def failing(_prompt: str) -> tuple[str | None, str]:
        kind, code = "timeout", "watchdog"
        raise OneShotError(kind, code)

    result = assess(CHANGES, ask=failing)
    assert (result.visible, result.confident) == (True, False)


def test_a_diff_too_large_to_read_whole_is_not_sent() -> None:
    sent: list[str] = []

    def spy(prompt: str) -> tuple[str | None, str]:
        sent.append(prompt)
        return None, ""

    result = assess({"a.ts": "x" * (MAX_DIFF_CHARS + 1)}, ask=spy)
    assert sent == []
    assert result.settles_as_no is False


def test_a_credential_in_a_diff_never_reaches_the_model() -> None:
    sent: list[str] = []

    def spy(prompt: str) -> tuple[str | None, str]:
        sent.append(prompt)
        return None, ""

    assess({"a.ts": 'const apiKey = "sk-abcdefghijklmnopqrstuvwxyz0123"'}, ask=spy)
    assert "sk-abcdefghijklmnopqrstuvwxyz0123" not in sent[0]


class TestTheDecisionModelIsAskedBeside(TestCase):
    @contextmanager
    def _language_model_says(self, answer: dict[str, object]) -> Iterator[MagicMock]:
        with (
            patch.object(e2e_need_assessor, "credentialed_harness"),
            patch.object(e2e_need_assessor, "resolve_tier", return_value="model-x"),
            patch.object(one_shot, "run_one_shot_strict", return_value=json.dumps(answer)) as llm,
        ):
            yield llm

    def test_the_language_model_settles_the_change_and_the_diffs_never_reach_the_decision_model(self) -> None:
        with (
            self._language_model_says({"visible": "no", "confident": True, "reason": "a rename"}),
            DecisionModelStub(choosing("1", {"1": 0.97, "2": 0.03})).serving("yes") as model,
        ):
            result = assess(CHANGES)

        assert result.settles_as_no
        assert (model.requests, recorded_rows()) == ([], [])

    def test_once_trusted_the_decision_model_can_keep_the_requirement_and_never_lift_it(self) -> None:
        asked = need_question(changes_prompt(CHANGES), writer=Writer.OWN_REPOSITORY)
        for choice, keeps, llm_asked in (("1", True, False), ("2", False, True)):
            with (
                self.subTest(choice=choice),
                trusted(Kind.E2E_NEED),
                self._language_model_says({"visible": "no", "confident": True, "reason": "a rename"}) as llm,
                DecisionModelStub(choosing(choice, {choice: 0.99})).serving("yes") as model,
            ):
                raw = judge(asked, harness=MagicMock()).value

                assert ('"visible": "yes"' in str(raw)) is keeps
                assert llm.called is llm_asked
                assert list(model.bodies[0]["questions"]["decision"]["criteria"]) == [
                    "visible",
                    "not visible",
                    "unclear",
                ]
                assert "trim.guard.ts" in model.bodies[0]["state"]
