"""The owner-question card: what it must carry, what it refuses, and how it reads as plain text."""

import dataclasses
import json
from collections.abc import Callable

import pytest

from teatree.core.modelkit import question_card
from teatree.core.modelkit.card_subject import COLLEAGUE_REFUSAL, CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import (
    MAX_QUESTION_CHARS,
    MAX_WORDS,
    CardOption,
    QuestionCard,
    counted,
    internal_shorthand,
    plain_text,
    shown_problems,
    word_count,
    word_limit_problem,
)


def test_card_subject_round_trips_through_evidence() -> None:
    card = QuestionCard(
        decision=AdminDecision.ARCHITECTURE,
        checked=("The change is ready for review.",),
        blocker="The merge waits for the owner.",
        why="The owner needs to read the change before it merges.",
        subject="https://code.acme.test/repo/pull/12",
    )

    assert card.to_evidence()["subject"] == card.subject
    assert QuestionCard.from_row(card.to_evidence(), "") == card


def test_a_long_title_of_three_sentences_is_shown_in_full() -> None:
    title = (
        "The widget team ships the new order summary page to every customer this week. "
        "The page shows the items, the total and the delivery date on one screen, without scrolling. "
        "Support asked for a short note before the release so that nobody is surprised by the change."
    )
    assert len(title) > 250
    assert title.count(". ") == 2

    assert question_card.safe_card_title(title, "this ticket") == title


def test_a_title_with_slack_markup_or_shorthand_still_falls_back() -> None:
    assert question_card.safe_card_title("Fix <!channel> now", "this ticket") == "this ticket"
    assert question_card.safe_card_title("Run fix_round again", "this ticket") == "this ticket"


SAMPLE_QUESTION = "Can you mention the bot once (type @ and its name) in any Slack channel?"
SAMPLE_WHY = "This tells me whether it is set up for channels or only for our direct messages."
SAMPLE_TEXT = """\
ref: question 42

Can you mention the bot once (type @ and its name) in any Slack channel?
This tells me whether it is set up for channels or only for our direct messages.

What I checked:
- The bot answers direct messages.

*Done* (recommended): I check which setup is installed.
*Later*: I ask you again later."""

SAMPLE_CARD = QuestionCard(
    decision=AdminDecision.ARCHITECTURE,
    checked=("The bot answers direct messages.",),
    blocker="Only the owner can say which setup is wanted.",
    why=SAMPLE_WHY,
    options=(
        CardOption("Done", "I check which setup is installed.", recommended=True),
        CardOption("Later", "I ask you again later."),
    ),
)


def _with_quote_of_words(card: QuestionCard, question: str, total: int) -> QuestionCard:
    base = word_count(plain_text(dataclasses.replace(card, quoted="x").view(question, ref=1))) - 1
    return dataclasses.replace(card, quoted=" ".join(["word"] * (total - base)))


_B = CardOption("Later", "I ask you again later.")


def _options(*labels: str, recommended: int | None = 0) -> tuple[CardOption, ...]:
    return tuple(
        CardOption(label, "I carry on.", recommended=index == recommended) for index, label in enumerate(labels)
    )


class TestTheApprovedSample:
    def test_the_approved_sample_counts_44_words_besides_what_it_checked(self) -> None:
        text = plain_text(SAMPLE_CARD.view(SAMPLE_QUESTION, ref=42))

        assert text == SAMPLE_TEXT
        assert word_count(text) == 44 + word_count("What I checked: The bot answers direct messages.")

    def test_a_link_counts_as_the_words_the_owner_reads(self) -> None:
        labelled = "Can you read <https://git.acme.example/widgets/pulls/7|this pull request>?"

        assert word_count(labelled) == word_count("Can you read this pull request?") == 6
        assert word_count("Can you read https://git.acme.example/widgets/pulls/7 today?") == 5

    def test_the_ref_line_is_not_counted(self) -> None:
        assert word_count("Is it fine?\nref: question 7") == word_count("Is it fine?") == 3

    def test_the_sample_card_has_no_problems(self) -> None:
        assert SAMPLE_CARD.problems(SAMPLE_QUESTION) == []

    def test_the_factory_words_are_capped_at_120(self) -> None:
        problem = word_limit_problem(" ".join(["word"] * (MAX_WORDS + 1)))

        assert "121 words" in problem
        assert "120" in problem
        assert word_limit_problem(" ".join(["word"] * MAX_WORDS)) == ""

    def test_a_quote_keeps_its_words_and_is_not_counted(self) -> None:
        long_quote = _with_quote_of_words(SAMPLE_CARD, SAMPLE_QUESTION, MAX_WORDS + 60)

        assert long_quote.problems(SAMPLE_QUESTION) == []
        assert long_quote.quoted in plain_text(long_quote.view(SAMPLE_QUESTION, ref=1))


class TestTheLayout:
    def test_a_card_without_options_asks_for_a_reply_in_the_thread(self) -> None:
        card = dataclasses.replace(SAMPLE_CARD, options=())

        text = plain_text(card.view(SAMPLE_QUESTION, ref=3))

        assert text.splitlines()[-1] == ("Reply here with your decision in your own words; that closes this card.")
        assert "*" not in text

    def test_a_quote_sits_between_the_why_and_the_options(self) -> None:
        card = dataclasses.replace(SAMPLE_CARD, quoted="Thanks, see you soon.")

        lines = plain_text(card.view(SAMPLE_QUESTION, ref=3)).splitlines()

        assert lines[4:7] == ["", "> Thanks, see you soon.", ""]
        assert "" not in lines[2:4] + lines[7:9]

    def test_an_option_without_a_description_renders_its_label_alone(self) -> None:
        card = dataclasses.replace(SAMPLE_CARD, options=(CardOption("Yes", ""), CardOption("No", "")))

        assert plain_text(card.view(SAMPLE_QUESTION, ref=3)).endswith("*Yes*\n*No*")


_MR = CardSubject.merge_request("https://git.acme.example/widgets/pulls/7", "Show the delivery date on the summary")


class TestTheSubjectAndSilenceLines:
    def test_a_card_opens_with_its_ref_then_its_subject_and_says_nothing_constant(self) -> None:
        text = plain_text(dataclasses.replace(SAMPLE_CARD, about=_MR).view(SAMPLE_QUESTION, ref=3))

        assert text.splitlines()[:4] == ["ref: question 3", _MR.link(), "", SAMPLE_QUESTION]
        assert "If you do not answer" not in text
        assert "Or reply in this thread" not in text

    def test_a_producer_states_its_own_action_on_silence(self) -> None:
        card = dataclasses.replace(SAMPLE_CARD, about=_MR, if_unanswered="I park the ticket in three days.")

        assert "If you do not answer: I park the ticket in three days." in plain_text(card.view(SAMPLE_QUESTION))
        assert card.problems(SAMPLE_QUESTION) == []
        assert (
            "the silence line"
            in dataclasses.replace(card, if_unanswered="I run fix_round.").problems(SAMPLE_QUESTION)[0]
        )

    def test_the_subject_and_silence_lines_count_toward_the_word_budget(self) -> None:
        plain = word_count(SAMPLE_CARD.view(SAMPLE_QUESTION).limited_words())
        named = dataclasses.replace(SAMPLE_CARD, about=_MR, if_unanswered="I park it.")

        assert word_count(named.view(SAMPLE_QUESTION).limited_words()) > plain

    def test_a_card_about_a_colleagues_merge_request_is_refused(self) -> None:
        card = dataclasses.replace(SAMPLE_CARD, about=dataclasses.replace(_MR, colleague=True))

        assert card.problems(SAMPLE_QUESTION) == [COLLEAGUE_REFUSAL]

    def test_the_subject_and_silence_line_come_back_from_the_row(self) -> None:
        card = dataclasses.replace(SAMPLE_CARD, about=_MR, if_unanswered="I park it.")

        assert QuestionCard.from_row(card.to_evidence(), card.options_json()) == card


_Mutate = Callable[[QuestionCard], QuestionCard]


def _set(**changes: object) -> _Mutate:
    return lambda card: dataclasses.replace(card, **changes)


_SHORTHAND_FIELDS: dict[str, Callable[[str], _Mutate]] = {
    "why": lambda token: _set(why=f"This is about {token} today."),
    "checked fact": lambda token: _set(checked=(f"I read {token} today.",)),
    "blocker": lambda token: _set(blocker=f"Only the owner knows {token}."),
    "option label": lambda token: _set(options=_options(f"Use {token}", "Later")),
    "option consequence": lambda token: _set(
        options=(CardOption("Go", f"I use {token}.", recommended=True), CardOption("Wait", "I wait."))
    ),
}
_SHORTHAND_TOKENS = [
    "#42",
    "rule 1",
    "widget_count",
    "acme_only",
    "101, 102, 103",
    "src/teatree/core/notify.py",
    "`t3 run`",
    "--force",
    "mode=fast",
    "deferred",
]


class TestCardProblems:
    @pytest.mark.parametrize(
        ("mutate", "expected"),
        [
            pytest.param(_set(blocker=""), "blocker", id="no blocker"),
            pytest.param(_set(why=""), "why", id="no why"),
            pytest.param(_set(why="It matters. It really does."), "why", id="two why sentences"),
            pytest.param(_set(checked=()), "checked", id="no checked fact"),
            pytest.param(_set(options=_options("Only")), "option", id="one option"),
            pytest.param(
                _set(options=(CardOption("A", "", recommended=True), CardOption("B", "y"))),
                "consequence",
                id="no consequence",
            ),
            pytest.param(_set(options=_options("A", "B", "C", "D", "E")), "option", id="five options"),
            pytest.param(_set(options=_options("Same", "Same")), "duplicate", id="duplicate labels"),
            pytest.param(_set(options=_options("A", "B", recommended=None)), "recommended", id="no recommended"),
            pytest.param(
                _set(options=(CardOption("A", "x", recommended=True), CardOption("B", "y", recommended=True))),
                "recommended",
                id="two recommended",
            ),
            pytest.param(_set(options=_options("A", "B", recommended=1)), "first", id="not first"),
            pytest.param(_set(blocker="b" * 201), "blocker", id="blocker over cap"),
            pytest.param(_set(why="w" * 201 + "."), "why", id="why over cap"),
            pytest.param(
                _set(options=(CardOption("L" * 41, "x", recommended=True), CardOption("B", "y"))),
                "label",
                id="label over cap",
            ),
            pytest.param(_set(allows_gate="raw_merge"), "cannot allow the gate", id="a gate no card may allow"),
            pytest.param(_set(allows_gate="raw_issue_write"), "pass --subject-url", id="an allowed gate with no issue"),
            pytest.param(
                _set(options=(CardOption("Record one from your terminal", "I post it.", recommended=True), _B)),
                "do a step",
                id="a terminal option",
            ),
            pytest.param(
                _set(options=(CardOption("Go", "Run the command that records it.", recommended=True), _B)),
                "do a step",
                id="a command to run",
            ),
            pytest.param(
                _set(
                    options=(CardOption("Go", "I post it.", recommended=True), CardOption("Post it yourself", "Wait."))
                ),
                "do a step",
                id="post it yourself",
            ),
            pytest.param(
                _set(options=(CardOption("Go", "I post it.", recommended=True), CardOption("Wait", "You paste it."))),
                "do a step",
                id="you paste it",
            ),
            pytest.param(
                _set(options=(CardOption("A", "d" * 161, recommended=True), CardOption("B", "y"))),
                "consequence",
                id="consequence over cap",
            ),
        ],
    )
    def test_card_problems(self, mutate: _Mutate, expected: str) -> None:
        problems = mutate(SAMPLE_CARD).problems(SAMPLE_QUESTION)

        assert problems
        assert any(expected in problem for problem in problems), problems

    def test_a_card_that_allows_a_gate_shows_it_with_the_bare_link_on_its_yes_option(self) -> None:
        issue = CardSubject.issue("https://code.acme.test/acme/widgets/-/issues/9", "Keep the price steady")

        card = dataclasses.replace(SAMPLE_CARD, about=issue, allows_gate="raw_issue_write")

        assert [option.description for option in card.options] == [
            f"Lets me post a note on {issue.url}",
            SAMPLE_CARD.options[1].description,
        ]
        assert card.problems(SAMPLE_QUESTION) == []
        assert QuestionCard.from_row(card.to_evidence(), card.options_json()) == card

    def test_an_option_that_describes_what_the_factory_does_is_not_a_step_for_the_owner(self) -> None:
        options = (CardOption("Approve", "Lets this one command run once.", recommended=True), _B)

        assert dataclasses.replace(SAMPLE_CARD, options=options).problems(SAMPLE_QUESTION) == []

    def test_a_sentence_that_only_tells_what_happened_in_a_terminal_is_not_an_option_step(self) -> None:
        card = dataclasses.replace(SAMPLE_CARD, why="You said in the terminal to merge it, and the gate wants a tap.")

        assert card.problems(SAMPLE_QUESTION) == []

    @pytest.mark.parametrize(("limit", "count"), [("MAX_OPTIONS", 5), ("MIN_OPTIONS", 1)])
    def test_the_option_count_is_checked_against_the_stated_limits(
        self, monkeypatch: pytest.MonkeyPatch, limit: str, count: int
    ) -> None:
        card = dataclasses.replace(SAMPLE_CARD, options=_options(*"ABCDE"[:count]))
        assert any("option" in problem for problem in card.problems(SAMPLE_QUESTION))

        monkeypatch.setattr(question_card, limit, count)

        assert card.problems(SAMPLE_QUESTION) == []

    @pytest.mark.parametrize(
        "question",
        ["Can you mention the bot", "Can you? Or not?", "q" * 161 + "?", "Can you\nmention the bot?"],
        ids=["no question mark", "two sentences", "over cap", "two lines"],
    )
    def test_the_question_must_be_one_short_sentence_ending_in_a_question_mark(self, question: str) -> None:
        assert any("question" in problem for problem in SAMPLE_CARD.problems(question))

    def test_a_link_counts_as_the_label_the_owner_reads(self) -> None:
        url = "https://git.acme.example/group/subgroup/nested/project/-/merge_requests/123456/diffs?view=inline"
        question = f"Can I post the review request for <{url}|this pull request> without an independent review?"

        assert len(question) > MAX_QUESTION_CHARS
        assert SAMPLE_CARD.problems(question) == []

    def test_a_question_that_reads_over_the_cap_is_refused_whatever_its_links(self) -> None:
        question = f"Can I post <https://git.acme.example/x|{'q' * 150}> today?"

        problems = SAMPLE_CARD.problems(question)

        assert any("the question is 168 characters; at most 160" in problem for problem in problems), problems

    @pytest.mark.parametrize("token", _SHORTHAND_TOKENS)
    @pytest.mark.parametrize("field", sorted(_SHORTHAND_FIELDS))
    def test_internal_shorthand_is_refused_wherever_the_owner_or_the_reader_sees_it(
        self, field: str, token: str
    ) -> None:
        problems = _SHORTHAND_FIELDS[field](token)(SAMPLE_CARD).problems(SAMPLE_QUESTION)

        assert any(token.strip("`") in problem for problem in problems), problems

    @pytest.mark.parametrize("token", _SHORTHAND_TOKENS)
    def test_a_quote_keeps_the_words_of_whoever_wrote_them(self, token: str) -> None:
        assert _set(quoted=f"Please read {token} first.")(SAMPLE_CARD).problems(SAMPLE_QUESTION) == []

    @pytest.mark.parametrize("token", _SHORTHAND_TOKENS)
    def test_internal_shorthand_in_the_question_is_refused(self, token: str) -> None:
        problems = SAMPLE_CARD.problems(f"Can you open {token} today?")

        assert any(token.strip("`") in problem for problem in problems), problems

    @pytest.mark.parametrize("text", ["Is this and/or that fine?", "Is 24/7 fine?", "Does CI/CD pass, e.g. today?"])
    def test_everyday_slashes_and_abbreviations_pass(self, text: str) -> None:
        assert SAMPLE_CARD.problems(text) == []

    def test_every_problem_is_listed_at_once(self) -> None:
        card = dataclasses.replace(SAMPLE_CARD, blocker="", why="")

        problems = card.problems("Can you open #42")

        assert len(problems) >= 4


class TestInternalShorthand:
    @pytest.mark.parametrize(
        ("text", "tokens"),
        [
            ("see #105 now", ["#105"]),
            ("see !7 now", ["!7"]),
            ("see ticket 104 now", ["ticket 104"]),
            ("see Pull Request 9 now", ["Pull Request 9"]),
            ("ids 101, 102, 103 here", ["101, 102, 103"]),
            ("ids 101/102 here", ["101/102"]),
            ("the widget_count field", ["widget_count"]),
            ("see acme.widgets.core now", ["acme.widgets.core"]),
            ("commit 3f9a1c2b7d now", ["3f9a1c2b7d"]),
            ("edit ~/notes today", ["~/notes"]),
            ("edit settings.toml today", ["settings.toml"]),
            ("run `make test` now", ["`make test`"]),
            ("run it with --force now", ["--force"]),
            ("set mode=fast now", ["mode=fast"]),
            ("it was DEFERRED once", ["DEFERRED"]),
        ],
    )
    def test_names_the_offending_token(self, text: str, tokens: list[str]) -> None:
        assert internal_shorthand(text) == tokens

    @pytest.mark.parametrize(
        "text",
        [
            "and/or, 24/7, CI/CD and e.g. i.e. pass",
            "on 10/10/2026 at 08:00",
            "about 1,000,000 widgets, 12 of them",
            "version 3.14 ships",
            "a deadbeef cafe word",
            "see https://git.acme.example/widgets/issues/42 now",
            "read <https://git.acme.example/widgets/issues/42|the widget issue> now",
        ],
    )
    def test_ordinary_text_and_urls_pass(self, text: str) -> None:
        assert internal_shorthand(text) == []

    def test_a_link_label_is_linted_while_its_url_is_not(self) -> None:
        assert internal_shorthand("read <https://git.acme.example/widgets/issues/42|issue #42> now") == ["issue #42"]

    def test_tokens_come_back_in_reading_order_without_overlap(self) -> None:
        assert internal_shorthand("ticket #104 then widget_count then #9") == ["ticket #104", "widget_count", "#9"]


class TestEvidenceRoundTrip:
    def test_the_stored_fields_come_back_from_the_row(self) -> None:
        card = dataclasses.replace(SAMPLE_CARD, quoted="Thanks, see you soon.")

        restored = QuestionCard.from_row(card.to_evidence(), card.options_json())

        assert restored == card

    def test_a_row_without_a_why_is_a_legacy_row(self) -> None:
        legacy = {"decision": "product_scope", "checked": ["a fact"]}

        assert QuestionCard.from_row(legacy, "") is None
        assert QuestionCard.from_row({}, "") is None

    def test_the_options_keep_the_ask_user_question_shape(self) -> None:
        [first, second] = json.loads(SAMPLE_CARD.options_json())

        assert first == {"label": "Done", "description": "I check which setup is installed.", "recommended": True}
        assert second == {"label": "Later", "description": "I ask you again later."}

    def test_a_card_without_options_stores_no_options(self) -> None:
        assert dataclasses.replace(SAMPLE_CARD, options=()).options_json() == ""


class TestWithQuote:
    def test_a_quote_that_keeps_the_card_valid_is_added_on_one_line(self) -> None:
        card = SAMPLE_CARD.with_quote(SAMPLE_QUESTION, "Thanks,\n  see you   soon.")

        assert card.quoted == "Thanks, see you soon."

    def test_a_quote_with_shorthand_is_kept_as_written(self) -> None:
        card = SAMPLE_CARD.with_quote(SAMPLE_QUESTION, "Please read widget_count first.")

        assert card.quoted == "Please read widget_count first."

    def test_the_problems_of_a_quote_are_those_of_the_card_carrying_it(self) -> None:
        assert SAMPLE_CARD.quote_problems(SAMPLE_QUESTION, "See #42 today.") == []
        [problem] = dataclasses.replace(SAMPLE_CARD, why="").quote_problems(SAMPLE_QUESTION, "See #42 today.")
        assert "why" in problem

    def test_a_blank_quote_changes_nothing(self) -> None:
        assert SAMPLE_CARD.with_quote(SAMPLE_QUESTION, "  \n ") is SAMPLE_CARD

    def test_a_long_quote_is_kept_in_full(self) -> None:
        assert SAMPLE_CARD.with_quote(SAMPLE_QUESTION, "word " * 100).quoted == " ".join(["word"] * 100)


class TestFromEnvelope:
    def test_rules_file_stop_keeps_the_exact_proposed_text(self) -> None:
        result = {
            "user_input_kind": "architecture",
            "user_input_checked": ["The current rule is narrower."],
            "user_input_card": {
                "why": "The rule needs an owner choice.",
                "blocker": "Only the owner can decide the wording.",
                "options": [],
                "proposed_text": "Answer settled questions before asking the owner.",
            },
        }

        card = QuestionCard.from_envelope(result)

        assert card is not None
        assert card.quoted == "Answer settled questions before asking the owner."
        assert card.problems("Should I change the rules file?") == []

    def test_rules_file_stop_flattens_a_multiline_proposal(self) -> None:
        card = QuestionCard.from_envelope(
            {
                "user_input_kind": "architecture",
                "user_input_checked": ["The current rule is ambiguous."],
                "user_input_card": {
                    "why": "The rule needs a clear sentence before it can be changed.",
                    "blocker": "Only the owner can approve a rules file change.",
                    "proposed_text": "Answer settled questions\n before asking the owner.",
                },
            }
        )
        assert card is not None
        assert card.quoted == "Answer settled questions before asking the owner."
        assert card.problems("Should I change the rules file?") == []

    def test_builds_the_card_from_the_stop_keys(self) -> None:
        card = QuestionCard.from_envelope(
            {
                "user_input_kind": "architecture",
                "user_input_checked": ["The bot answers direct messages."],
                "user_input_card": {
                    "why": SAMPLE_WHY,
                    "blocker": "Only the owner can say which setup is wanted.",
                    "options": [
                        {"label": "Done", "description": "I check which setup is installed.", "recommended": True},
                        {"label": "Later", "description": "I ask you again later."},
                    ],
                },
            }
        )

        assert card == SAMPLE_CARD

    @pytest.mark.parametrize("result", [{}, {"user_input_kind": "whim", "user_input_card": {"why": "w"}}])
    def test_a_stop_naming_no_owner_decision_has_no_card(self, result: dict[str, object]) -> None:
        assert QuestionCard.from_envelope(result) is None

    @pytest.mark.parametrize(
        "result",
        [
            {"user_input_kind": "architecture", "user_input_checked": ["x"]},
            {"user_input_kind": "architecture", "user_input_checked": ["x"], "user_input_card": "text"},
            {"user_input_kind": "architecture", "user_input_checked": "x", "user_input_card": {"why": "w"}},
            {"user_input_kind": "architecture", "user_input_checked": ["x"], "user_input_card": {"options": "no"}},
        ],
    )
    def test_a_mistyped_key_leaves_a_gap_the_card_names(self, result: dict[str, object]) -> None:
        card = QuestionCard.from_envelope(result)

        assert card is not None
        assert any("required" in problem or "checked facts" in problem for problem in card.problems("Is it fine?"))


@pytest.mark.parametrize(("count", "expected"), [(0, "0 commits"), (1, "1 commit"), (2, "2 commits")])
def test_a_count_agrees_with_its_noun(count: int, expected: str) -> None:
    assert counted(count, "commit") == expected


def test_a_file_name_is_shorthand_on_a_slack_card() -> None:
    assert any(
        "settings.toml" in problem for problem in shown_problems(SAMPLE_CARD.view("Can you open settings.toml today?"))
    )
