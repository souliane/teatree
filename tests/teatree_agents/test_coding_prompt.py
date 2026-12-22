"""The coding directive carries the merge critic's checklist, built from the one source the contract uses."""

from pathlib import Path

from django.test import TestCase

from teatree.agents.coding_prompt import COMMENT_POLICY, DELEGATION_CLAUSES, _coding_phase_directive
from teatree.agents.prompt import build_system_context, build_task_prompt
from teatree.core.gates.merge_quality_gate import build_merge_quality_contract
from teatree.core.models import Session, Task, Ticket
from teatree.core.review.critic_rubric import (
    _MERGE_TRANSITION,
    EXHAUSTIVE_TEST_VALUE_RULE,
    llm_items,
    merge_item_questions,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
_POLICY_OPENING = COMMENT_POLICY[:40]


class TestTheDirectiveCarriesTheMergeSelfCheck(TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.directive = "\n".join(_coding_phase_directive())
        self.contract = build_merge_quality_contract(Ticket.objects.create(overlay="t3-teatree"), "a" * 40)

    def test_it_asks_every_merge_question(self) -> None:
        for item in llm_items(_MERGE_TRANSITION):
            assert f"{item.slug}: {item.adversarial_question}" in self.directive

    def test_it_states_the_exhaustive_citation_rule(self) -> None:
        assert "EVERY redundant or vacuous test in ONE `test_value` citation" in self.directive

    def test_the_questions_and_the_rule_are_the_ones_the_contract_renders(self) -> None:
        for shared in (merge_item_questions(), EXHAUSTIVE_TEST_VALUE_RULE):
            assert shared in self.directive
            assert shared in self.contract


class TestBothCodingEntryPointsOpenWithTheCommentPolicy(TestCase):
    def setUp(self) -> None:
        super().setUp()
        ticket = Ticket.objects.create()
        session = Session.objects.create(ticket=ticket)
        self.coding = Task.objects.create(ticket=ticket, session=session, phase="coding")
        self.planning = Task.objects.create(ticket=ticket, session=session, phase="planning")

    def test_the_policy_is_the_code_skills_established_bytes(self) -> None:
        skill = (REPO_ROOT / "skills" / "code" / "SKILL.md").read_text(encoding="utf-8")

        assert f"```text\n{COMMENT_POLICY}\n```" in skill
        for clause in DELEGATION_CLAUSES:
            assert f"\n{clause}\n" in skill, clause

    def test_the_task_prompt_starts_with_the_policy_and_carries_every_delegation_clause(self) -> None:
        prompt = build_task_prompt(self.coding)

        assert prompt.startswith(f"{COMMENT_POLICY}\n")
        for clause in DELEGATION_CLAUSES:
            assert clause in prompt, clause

    def test_the_system_context_starts_with_the_policy_and_carries_every_delegation_clause(self) -> None:
        context = build_system_context(self.coding, skills=[])

        assert context.startswith(f"{COMMENT_POLICY}\n")
        for clause in DELEGATION_CLAUSES:
            assert clause in context, clause

    def test_a_phase_that_writes_no_code_is_not_given_the_coding_contract(self) -> None:
        for rendered in (build_task_prompt(self.planning), build_system_context(self.planning, skills=[])):
            assert COMMENT_POLICY not in rendered
            assert DELEGATION_CLAUSES[0] not in rendered


def test_the_policy_text_has_one_definition_in_the_source_tree() -> None:
    defining = [
        path.relative_to(REPO_ROOT).as_posix()
        for tree in ("src", "hooks", "tests")
        for path in (REPO_ROOT / tree).rglob("*.py")
        if _POLICY_OPENING in path.read_text(encoding="utf-8")
    ]

    assert defining == ["src/teatree/agents/coding_prompt.py"]
