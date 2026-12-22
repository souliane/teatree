"""An admin card says what each answer does in plain words: the factory word for a new attempt never reaches them."""

import ast
import json
from dataclasses import replace
from functools import cache
from pathlib import Path

import pytest

from teatree.core.modelkit.answer_text import qualified_answer
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import JARGON_WORDS, CardOption, QuestionCard
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.question_text import option_labels, picked_answer
from teatree.core.owner_question_message import answered_line, render_text
from teatree.loop import owner_card_composer
from teatree.started_tickets import asks
from tests.conformance._src_tree import parsed_file
from tests.teatree_started_tickets.test_started_tickets_card_recommendation import _card_after_a_failed_investigation

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"
_WORD = "rework"
_LABEL = "try again, building on what exists"
_HOME = "started_tickets/asks.py"

#: Machine-facing uses of the word, per file: a decision key, a transition, a command name, a metric key, an
#: agent brief, an operator refusal. A literal that still holds the word once these are taken out is a new use.
_MACHINE_FACING: dict[str, tuple[str, ...]] = {
    "cli/django_groups.py": ("rework-hold",),
    "core/factory/capabilities.py": ("rework-hold", "its rework task", "no HOLD to rework"),
    "core/management/commands/_rework_hold_commands.py": (
        "rework-hold",
        "rework_task",
        "would queue a rework task",
        "rework task ",
        "Report the rework without writing it.",
    ),
    "core/management/commands/_ship/gates.py": ("rework-hold",),
    "core/management/commands/approval_dial.py": (", rework=",),
    "core/modelkit/phases.py": ("[merge-rework]",),
    "core/modelkit/question_card.py": ("rework",),
    "core/publishing/reaction_claims.py": ("rework",),
    "core/modelkit/task_failure_taxonomy.py": ("Superseded by rework",),
    "core/models/self_review.py": (
        "rework-hold",
        "its rework clears it",
        "a HOLD is reworked only at",
        "there is nothing to rework",
    ),
    "core/models/ticket_scheduling.py": ("rework-hold", "ticket reworked"),
    "core/models/ticket_state_sets.py": ("rework",),
    "core/models/ticket_transition_labels.py": ("rework",),
    "session_guard/command_inventory.py": ("rework-hold",),
    "scorecard/badges.py": ("rework_rounds",),
    "scorecard/mr_card.py": ("rework_rounds",),
    _HOME: ("rework",),
    "types.py": ("rework",),
}


def _literals(tree: ast.Module) -> list[str]:
    """Every string literal of *tree* that is not a docstring, f-string parts included."""
    owners = (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, owners) and node.body and isinstance(node.body[0], ast.Expr)
    }
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings
    ]


def _unlisted_uses(relative: str, tree: ast.Module) -> list[str]:
    found = []
    for literal in _literals(tree):
        listed = _MACHINE_FACING.get(relative, ())
        rest = "" if literal in listed else literal
        for allowed in listed:
            rest = rest if allowed == _WORD else rest.replace(allowed, "")
        if _WORD in rest.lower():
            found.append(f"{relative}: {literal[:90]!r}")
    return found


@cache
def _source_trees() -> tuple[tuple[str, ast.Module], ...]:
    """The modules whose text holds the word or the label at all, parsed once: the others cannot hold a use."""
    paths = (path for path in sorted(_SRC.rglob("*.py")) if "migrations" not in path.parts)
    texts = ((path, path.read_text(encoding="utf-8")) for path in paths)
    return tuple(
        (path.relative_to(_SRC).as_posix(), parsed_file(path))
        for path, text in texts
        if _WORD in text.lower() or _LABEL in text
    )


def _card(**fields: object) -> QuestionCard:
    card = QuestionCard(
        decision=AdminDecision.ARCHITECTURE,
        checked=("The ticket stopped three times at the same step.",),
        blocker="The factory could not settle this from what it found.",
        why="The ticket stopped.",
        options=(CardOption("keep going", "start another attempt", recommended=True), CardOption("stop", "stop it")),
    )
    return replace(card, **fields)


@pytest.mark.parametrize(
    ("reply", "answer"),
    [
        ("rework", asks.Answer.REWORK),
        ("rework: split it", asks.Answer.REWORK),
        (_LABEL, asks.Answer.REWORK),
        ("Try again, building on what exists: split the migration", asks.Answer.REWORK),
        ("try again", asks.Answer.REWORK),
        ("try again: and keep the tests", asks.Answer.REWORK),
        ("investigate", asks.Answer.INVESTIGATE),
        ("Ignore: cancelled on purpose.", asks.Answer.IGNORE),
        ("resume", asks.Answer.RESUME),
        ("try", None),
        ("trying again later maybe", None),
        ("please read my earlier answer first", None),
    ],
)
def test_a_reply_is_read_by_its_plain_label_and_by_the_key_stored_answers_carry(
    reply: str, answer: asks.Answer | None
) -> None:
    assert asks.read_answer(reply) is answer


def test_every_answer_has_one_shown_label_and_none_shows_the_factory_word() -> None:
    labels = {answer: answer.shown_label for answer in asks.Answer}

    assert labels[asks.Answer.REWORK] == _LABEL
    assert len(set(labels.values())) == len(asks.Answer)
    assert not [label for label in labels.values() if _WORD in label.lower()]


@pytest.mark.parametrize(
    "worded",
    [
        {"why": "The factory cannot tell whether a rework would help."},
        {"if_unanswered": "the factory reworks the ticket on its own."},
        {"options": (CardOption("Rework", "try once more", recommended=True), CardOption("stop", "stop it"))},
        {"options": (CardOption("again", "the ticket is reworked", recommended=True), CardOption("stop", "stop it"))},
    ],
)
def test_a_card_the_factory_words_with_its_own_word_is_refused(worded: dict[str, object]) -> None:
    assert _WORD in JARGON_WORDS
    assert not _card().problems("Should the factory try again or stop?")

    problems = _card(**worded).problems("Should the factory try again or stop?")

    assert any("say it in plain words" in problem and _WORD in problem.lower() for problem in problems)


def test_a_question_with_the_factory_word_is_refused_and_a_quote_of_someone_s_words_is_not() -> None:
    assert any(_WORD in problem for problem in _card().problems("Should it rework, investigate, or ignore it?"))
    assert not _card(quoted="please stop using rework in the cards").problems("Should the factory try again?")


class TestPlainCardWords:
    @pytest.mark.django_db
    def test_the_card_for_a_ticket_that_keeps_stopping_names_each_answer_in_plain_words(self) -> None:
        _, card = _card_after_a_failed_investigation(7801)

        options = [(option["label"], option["description"]) for option in json.loads(card.options_json)]
        assert options == [
            (_LABEL, "keeps the work done"),
            ("investigate", "find what went wrong first"),
            ("ignore", "retire the ticket once its work is saved on the forge"),
            ("lift the cap", "one more round, this step only"),
        ]
        assert card.question == "Try again, investigate first, or drop it?"
        assert card.evidence[asks.RECOMMENDED_KEY] == asks.Answer.REWORK.value == _WORD
        assert _WORD not in render_text(card).lower()

    @pytest.mark.django_db
    def test_a_tap_on_the_plain_label_is_the_stored_decision_and_closes_the_card_in_plain_words(self) -> None:
        _, card = _card_after_a_failed_investigation(138)

        assert card.apply_answer(_LABEL, resolved_via=DeferredQuestion.ResolvedVia.SLACK)
        card.refresh_from_db()

        assert asks.read_answer(card.answer_text) is asks.Answer.REWORK
        assert answered_line(card).startswith(f"You chose: {_LABEL} - ")

    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("reply", "answer", "words"),
        [
            ("try again: use the other API", asks.Answer.REWORK, "use the other API"),
            ("Try again, building on what exists: use the other API", asks.Answer.REWORK, "use the other API"),
            ("ignore: not ours", asks.Answer.IGNORE, "not ours"),
            ("try again and use the other API", None, ""),
            ("trying again: split the migration out", None, ""),
            ("do not investigate: it is the same halt", None, ""),
        ],
    )
    def test_a_reply_that_leads_with_the_label_s_first_words_and_a_colon_stores_the_label_then_its_instructions(
        self, reply: str, answer: asks.Answer | None, words: str
    ) -> None:
        _, card = _card_after_a_failed_investigation(7804)

        stored = picked_answer(option_labels(card.options_json), reply)

        assert stored == (qualified_answer(answer.shown_label, words) if answer else None)
        assert asks.read_answer(stored or "") is answer

    @pytest.mark.django_db
    def test_the_composer_cannot_bring_the_word_back(self) -> None:
        _, card = _card_after_a_failed_investigation(7803)
        reply = {"decide": "ask", "reason": "needs them", "why": "After its own retries the factory cannot tell."}
        asked = json.dumps(
            {**reply, "question": "The factory keeps stopping; should it rework, investigate, or ignore?"}
        )
        plain = json.dumps({**reply, "question": "Should the factory try again, investigate first, or drop it?"})

        refused = owner_card_composer.compose_row(card, one_shot=lambda _facts: asked)
        worded = owner_card_composer.compose_row(card, one_shot=lambda _facts: plain)

        assert isinstance(refused, owner_card_composer.Failed)
        assert _WORD in refused.reason
        assert isinstance(worded, owner_card_composer.Composed)
        assert f'Never write "{_WORD}"' in owner_card_composer._SYSTEM_PROMPT


def test_the_composer_skill_carries_the_same_refusal() -> None:
    skill = (_SRC.parents[1] / "skills" / "escalation-composer" / "SKILL.md").read_text(encoding="utf-8")

    assert f'Never write "{_WORD}"' in skill


def test_no_text_in_the_source_tree_uses_the_word_outside_the_listed_machine_uses() -> None:
    trees = _source_trees()

    unlisted = [use for relative, tree in trees for use in _unlisted_uses(relative, tree)]
    stale = sorted(
        set(_MACHINE_FACING) - {relative for relative, tree in trees if _WORD in str(_literals(tree)).lower()}
    )

    assert unlisted == []
    assert stale == []


def test_the_plain_label_is_written_in_one_module() -> None:
    sites = sorted(relative for relative, tree in _source_trees() if any(_LABEL in text for text in _literals(tree)))

    assert sites == [_HOME]


def test_a_planted_use_is_seen() -> None:
    planted = ast.parse('LABEL = "rework"\nTEXT = f"should it rework {ticket}?"\n')

    assert len(_unlisted_uses("loop/some_card.py", planted)) == 2
    assert _unlisted_uses(_HOME, ast.parse('KEY = "rework"')) == []
    assert _unlisted_uses(_HOME, ast.parse('TEXT = "start your reply with rework:"')) != []
