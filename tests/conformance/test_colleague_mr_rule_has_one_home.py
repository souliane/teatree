"""The colleague merge request rule is stated once, keeps every point, and reaches the colleague brief."""

import re
from pathlib import Path

import pytest
from django.test import TestCase

from teatree.agents.phase_blocks import phase_specific_lines
from teatree.core.models import Session, Task, Ticket
from teatree.core.review import colleague_mr_rule
from teatree.core.review.colleague_mr_rule import COLLEAGUE_MR_RULE, COLLEAGUE_MR_RULE_POINTS

_REPO_ROOT = Path(__file__).resolve().parents[2]
_HOME = Path(colleague_mr_rule.__file__).resolve().relative_to(_REPO_ROOT).as_posix()
_SCANNED_ROOTS = ("skills", "agents", "docs", "src", "evals", "hooks")
_SCANNED_FILES = ("AGENTS.md", "docs/BLUEPRINT.md", "docs/ci.md", "CLAUDE.md", "README.md")
_SUFFIXES = frozenset({".md", ".py", ".yaml", ".yml", ".toml", ".txt", ".json"})

_SECOND_STATEMENT = re.compile(
    r"legit with certainty"
    r"|weird or risky"
    r"|really wanted"
    r"|more than (?:what )?(?:the|its) ticket asks"
    r"|never a reason to (?:block|hold)"
    r"|posted? (?:it )?as a question,? not a blocker",
    re.IGNORECASE,
)

_EVERY_POINT_SAYS: tuple[tuple[str, ...], ...] = (
    ("post nits", "`Nit:`"),
    ("double-check", "legit with certainty", "not posted", "question"),
    ("not sure whether a change is wanted", "don't block", "inline comment", "`nit` finding"),
    ("more than the ticket asks", "never a reason to block or to hold"),
    ("is this really wanted?", "weird or risky"),
    ("real breakage", "evidence", "never a hold", "never claims a review or an approval it did not do"),
    ("discussions", "a colleague already raised", "not returned again"),
)


def _second_statements(text: str) -> list[str]:
    return [match.group(0) for match in _SECOND_STATEMENT.finditer(text)]


def _scanned_paths() -> list[Path]:
    paths = [_REPO_ROOT / name for name in _SCANNED_FILES if (_REPO_ROOT / name).is_file()]
    for root in _SCANNED_ROOTS:
        paths.extend(path for path in (_REPO_ROOT / root).rglob("*") if path.is_file() and path.suffix in _SUFFIXES)
    return paths


class TestTheRuleHasOneHome:
    def test_no_file_but_the_home_states_the_rule(self) -> None:
        found = {
            path.relative_to(_REPO_ROOT).as_posix(): hits
            for path in _scanned_paths()
            if (hits := _second_statements(path.read_text(encoding="utf-8", errors="replace")))
        }

        assert _HOME in found, "the walk no longer reaches the home, so it proves nothing"
        assert {path: hits for path, hits in found.items() if path != _HOME} == {}

    @pytest.mark.parametrize(
        "planted",
        [
            "Every comment must be legit with certainty before it is posted.",
            "Only ask when the behaviour looks weird or risky.",
            'Ask "is this really wanted?" first.',
            "An MR that does more than the ticket asks is fine.",
            "Scope creep is never a reason to hold.",
            "A Blocker you cannot falsify is posted as a question, not a Blocker.",
        ],
    )
    def test_a_planted_second_statement_is_flagged(self, planted: str) -> None:
        assert _second_statements(planted)

    @pytest.mark.parametrize(
        "unrelated",
        [
            "Nit: rename `c` to `candidates`.",
            "labels = {FindingKind.NIT: 'Nit: ', FindingKind.BLOCKING: 'Blocker: '}",
            "The push destination is a URL the writer rules cannot read with certainty.",
            "Is this ticket's work still wanted before any task?",
        ],
    )
    def test_an_unrelated_text_is_not_flagged(self, unrelated: str) -> None:
        assert not _second_statements(unrelated)


@pytest.mark.parametrize(("point", "says"), list(zip(COLLEAGUE_MR_RULE_POINTS, _EVERY_POINT_SAYS, strict=True)))
def test_every_point_keeps_its_substance(point: str, says: tuple[str, ...]) -> None:
    assert [phrase for phrase in says if phrase.lower() not in point.lower()] == []


def test_the_rule_carries_every_point() -> None:
    assert all(point in COLLEAGUE_MR_RULE for point in COLLEAGUE_MR_RULE_POINTS)


class TestTheColleagueBriefCarriesTheRule(TestCase):
    def _reviewing_brief(self, role: Ticket.Role) -> str:
        ticket = Ticket.objects.create(
            issue_url="https://github.com/acme/widgets/issues/9", role=role, state=Ticket.State.WORK_STARTED
        )
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase="reviewing")
        return "\n".join(phase_specific_lines(task, []))

    def test_a_review_of_a_colleagues_merge_request_is_briefed_with_the_rule(self) -> None:
        assert COLLEAGUE_MR_RULE in self._reviewing_brief(Ticket.Role.REVIEWER)

    def test_the_review_of_our_own_work_is_not(self) -> None:
        assert COLLEAGUE_MR_RULE not in self._reviewing_brief(Ticket.Role.AUTHOR)
