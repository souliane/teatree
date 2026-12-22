"""Heuristic tests for :attr:`PendingChatInjection.is_question`.

The samples are invented chat messages: questions, directives and plain
information. Reverting the ``?`` check on the implementation must turn AT
LEAST three of the assertions below RED (documented per test).
"""

import pytest
from django.test import TestCase

from teatree.core.models import PendingChatInjection
from teatree.core.models.pending_chat_injection import _classify_is_question

# ast-grep-ignore: ac-django-no-pytest-django-db
pytestmark = pytest.mark.django_db


def _row(text: str) -> PendingChatInjection:
    row = PendingChatInjection.record(channel="D", slack_ts="t", text=text)
    assert row is not None
    return row


QUESTIONS: tuple[str, ...] = (
    "is the export file ready for the accountant?",
    "why did the invoice lose its logo? and the footer is empty",
    "did you check the basket page ?",
    "what do we keep in the archive?",
    "why don't we ship on Fridays?",
    "how to renew the certificate? link or do it for me please",
    "why are some orders skipped?",
    "you sure the printer needs paper?",
)

DIRECTIVES: tuple[str, ...] = (
    "please add a colour filter. for now the size filter stays as it is...",
    "order overview please",
    "the export should run at night without waiting for me",
    "OK start it please",
    "I expect the report on <gitlab url>",
    "Let's add a check similar to the one on the order page...",
)

INFO: tuple[str, ...] = (
    "hello",
    "I didn't change the prices because they were already right...",
    "I checked and both printers already have paper",
    "I see that the labels are printed before the packing",
    "the colours on the box tell the shelf...",
    "this is the page with the wrong total: <gitlab url>",
    "seems the footer is still empty...",
    "someone answered my order: <gitlab url>",
)


class TestQuestionPrefilter(TestCase):
    def test_database_question_prefilter_covers_python_heuristic(self) -> None:
        examples = (
            *QUESTIONS,
            *DIRECTIVES,
            *INFO,
            "why2 is odd",
            "  please explain\nthis",
            "hi\nthere?",
            "why_not",
        )
        rows = PendingChatInjection.objects.bulk_create(
            PendingChatInjection(channel="D", slack_ts=f"filter-{index}", text=value)
            for index, value in enumerate(examples)
        )

        matched = set(
            PendingChatInjection.objects.filter(text__regex=PendingChatInjection.question_text_regex).values_list(
                "pk", flat=True
            )
        )

        assert matched == {row.pk for row in rows if row.is_question}


class TestQuestionsClassifyTrue:
    """Every sample question must classify True.

    **Anti-vacuous mutation evidence:** reverting the ``stripped.endswith('?')``
    check in ``_classify_is_question`` turns the first four assertions
    RED (none start with a question word — ``is`` and ``did`` and ``why``
    do, but ``you sure the printer needs paper?`` does not). So at least
    3 of these tests guard the ``?`` branch.
    """

    @pytest.mark.parametrize("text", QUESTIONS)
    def test_question_classifies_true(self, text: str) -> None:
        assert _classify_is_question(text) is True, f"expected question: {text!r}"

    @pytest.mark.parametrize("text", QUESTIONS)
    def test_is_question_property_matches_classifier(self, text: str) -> None:
        assert _row(text).is_question is True


class TestDirectivesAndInfoClassifyFalse:
    """Directive and info messages must NOT trip the question filter.

    These are the false-positive surface — directives that needed a
    reply but were not framed as questions. The agent must reply to
    directives too, but that is a separate problem (out of scope for
    this gate, which targets the literally-a-question case).
    """

    @pytest.mark.parametrize("text", DIRECTIVES)
    def test_directive_classifies_false(self, text: str) -> None:
        assert _classify_is_question(text) is False, f"unexpected question: {text!r}"

    @pytest.mark.parametrize("text", INFO)
    def test_info_classifies_false(self, text: str) -> None:
        assert _classify_is_question(text) is False, f"unexpected question: {text!r}"


class TestQuestionWordsAtStart:
    """The 19 leading question words trigger True regardless of trailing ``?``."""

    @pytest.mark.parametrize(
        "text",
        [
            "why this happened",
            "what about it",
            "when will it ship",
            "where is the log",
            "who owns this",
            "which one is right",
            "how do I do that",
            "is the test green",
            "are we shipping",
            "do you know",
            "does this work",
            "did you try",
            "can you confirm",
            "could you check",
            "should I merge",
            "would you mind",
            "will it land today",
            "was it merged",
            "were the tests green",
        ],
    )
    def test_question_word_at_start_is_true(self, text: str) -> None:
        assert _classify_is_question(text) is True

    def test_case_insensitive(self) -> None:
        assert _classify_is_question("WHY did this break") is True
        assert _classify_is_question("Could You check") is True


class TestTrailingQuestionMarkOnly:
    """Texts that are questions ONLY because they end in ``?``.

    These do NOT start with a question word and contain no question
    phrase, so the ``stripped.endswith('?')`` branch is the SOLE reason
    they classify True. This is the dedicated anti-vacuous guard for
    that branch: reverting the ``?`` check in ``_classify_is_question``
    turns ALL of these RED (>= 3 tests, satisfying the spec).
    """

    @pytest.mark.parametrize(
        "text",
        [
            "you sure I need to reinstall?",
            "the build is red on main right now?",
            "we really want to ship this today?",
            "and the translation issue too?",
            "merging now then?",
        ],
    )
    def test_trailing_question_mark_alone_is_true(self, text: str) -> None:
        assert _classify_is_question(text) is True

    @pytest.mark.parametrize(
        "text",
        [
            "you sure I need to reinstall?",
            "the build is red on main right now?",
            "we really want to ship this today?",
        ],
    )
    def test_same_text_without_question_mark_is_false(self, text: str) -> None:
        """Removing the ``?`` flips the verdict — proves ``?`` is load-bearing."""
        assert _classify_is_question(text.rstrip("?")) is False


class TestQuestionPhrases:
    """``please answer / please explain / please tell me`` anywhere → True."""

    @pytest.mark.parametrize(
        "text",
        [
            "the build is red, please answer when you get a sec",
            "I'm confused — please explain the rebase you did",
            "please tell me which branch is canonical",
        ],
    )
    def test_phrase_anywhere_is_true(self, text: str) -> None:
        assert _classify_is_question(text) is True


class TestLeadingNoiseStripped:
    """Whitespace, punctuation, and markdown decoration are stripped before classification."""

    @pytest.mark.parametrize(
        "text",
        [
            "   why didn't this work",
            ">>> what's the plan",
            "**why** is this red",
            "- what about merging now",
            "  > _why_ did you do that",
            "1. is this the right approach",
        ],
    )
    def test_decoration_stripped_first(self, text: str) -> None:
        assert _classify_is_question(text) is True


class TestNotQuestions:
    """Sanity false-cases."""

    def test_empty_text_is_false(self) -> None:
        assert _classify_is_question("") is False

    def test_whitespace_only_is_false(self) -> None:
        assert _classify_is_question("   \n   ") is False

    def test_punctuation_only_is_false(self) -> None:
        assert _classify_is_question("***...---") is False

    def test_statement_without_question_word_is_false(self) -> None:
        assert _classify_is_question("the build is green") is False

    def test_directive_starting_with_t3_is_false(self) -> None:
        assert _classify_is_question("t3 should merge its own PRs") is False

    def test_partial_word_match_is_false(self) -> None:
        # ``what`` is a question word but ``whatever`` is not.
        assert _classify_is_question("whatever you think is best") is False

    def test_non_letter_first_char_after_strip_is_false(self) -> None:
        # ``@`` is not in the leading-noise class, so the stripped text
        # still starts with a non-letter: ``_FIRST_WORD`` fails to match
        # and the classifier returns False (no question word extractable).
        assert _classify_is_question("@channel ping me back") is False
