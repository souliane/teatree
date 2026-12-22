"""A finding that shares a run of 8 words with a person is restated with a pointer; nothing else is touched."""

import pytest

from teatree.hooks.verbatim_paste import CLEAN, scan_body
from teatree.loops.dream._shared import SLACK_CARD_KIND, SLACK_DM_KIND
from teatree.loops.dream.own_words import in_own_words, person_lines

_SAID_HEAD = "the order report must list every"
_SAID_TAIL = "article number and never only the colours we counted yesterday"
_SAID = f"{_SAID_HEAD} {_SAID_TAIL}"
_PERSON = [_SAID]
_LONG_SAID = " ".join([_SAID] + [f"and then I also explained detail number {index} at length" for index in range(40)])
_TRANSCRIPT_KIND = "main"


def _said_with(inserted: str) -> str:
    return " ".join(part for part in (_SAID_HEAD, inserted, _SAID_TAIL) if part)


class TestPersonLines:
    def test_keeps_only_a_persons_turns_not_the_assistants_or_a_dispatch_brief(self) -> None:
        text = "\n".join(
            [
                f'{{"role": "user"}} {_SAID}',
                '{"role": "assistant"} I will list the article numbers from now on.',
                '{"role": "user"} you are the coder. work on ticket 12 and run the tests.',
            ]
        )

        assert person_lines(text, kind=_TRANSCRIPT_KIND) == [_SAID]

    def test_keeps_a_persons_message_however_long(self) -> None:
        assert len(_LONG_SAID) > 800

        assert person_lines(f'{{"role": "user"}} {_LONG_SAID}', kind=_TRANSCRIPT_KIND) == [_LONG_SAID]

    @pytest.mark.parametrize("kind", [SLACK_CARD_KIND, SLACK_DM_KIND])
    def test_a_slack_message_that_opens_like_a_brief_is_still_a_persons(self, kind: str) -> None:
        said = "you are the reason this card was asked twice, so ask it once"
        line = f'{{"role": "user"}} {said}'

        assert person_lines(line, kind=kind) == [said]
        assert person_lines(line, kind=_TRANSCRIPT_KIND) == []


class TestInOwnWords:
    def test_a_rule_that_copies_a_persons_run_points_at_the_source_instead(self) -> None:
        rule = f"Always remember that {_SAID}. Then stop."

        restated = in_own_words(rule, _PERSON, "card 42")

        assert restated == "Always remember that (see card 42). Then stop."
        assert scan_body(restated, operator_messages=_PERSON, prose_run_words=8).outcome == CLEAN

    def test_a_smart_quote_and_other_case_do_not_hide_the_copy(self) -> None:
        said = ["I don\u2019t want the order report to list only the colours we counted yesterday"]
        rule = "I DON'T WANT THE ORDER REPORT TO LIST ONLY THE COLOURS WE COUNTED YESTERDAY, so list articles."

        restated = in_own_words(rule, said, "card 7")

        assert scan_body(restated, operator_messages=said, prose_run_words=8).outcome == CLEAN
        assert "(see card 7)" in restated

    def test_a_rule_in_the_factorys_own_words_is_left_alone(self) -> None:
        rule = "The order report names each article by number."

        assert in_own_words(rule, _PERSON, "card 42") == rule

    def test_a_run_shorter_than_eight_words_is_left_alone(self) -> None:
        rule = "Never list only the colours we counted yesterday, whatever else the update holds."

        assert in_own_words(rule, _PERSON, "card 42") == rule

    @pytest.mark.parametrize(
        ("persons_insert", "rules_insert"),
        [
            pytest.param("lesson_digest.py", "lesson_digest.py", id="underscore-identifier-and-file-name"),
            pytest.param("caf\u00e9", "caf\u00e9", id="accented-word"),
            pytest.param("\u0130stanbul", "\u0130stanbul", id="capital-letter-that-lowercases-to-two-characters"),
            pytest.param("", "`x`", id="inline-code"),
            pytest.param("", "https://example.com/a_b", id="url"),
        ],
    )
    def test_a_run_the_scanner_reads_through_code_or_symbols_is_replaced_alone(
        self, persons_insert: str, rules_insert: str
    ) -> None:
        rule = f"Always remember that {_said_with(rules_insert)}. Then stop."

        restated = in_own_words(rule, [_said_with(persons_insert)], "card 42")

        assert restated == "Always remember that (see card 42). Then stop."

    def test_a_run_joined_only_by_the_scan_across_two_quotes_replaces_the_whole_rule(self) -> None:
        rule = f"> {_SAID_HEAD}\nIn between the factory adds its own words.\n> {_SAID_TAIL}"

        assert in_own_words(rule, _PERSON, "card 42") == "See card 42 for this finding's wording."

    def test_a_very_long_copy_is_removed_whole(self) -> None:
        said = [" ".join(f"word{index}" for index in range(80))]
        rule = f"Rule: {said[0]} end"

        assert in_own_words(rule, said, "card 42") == "Rule: (see card 42) end"
