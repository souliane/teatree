from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase

from teatree.agent_sandbox.push_gates import TRUSTED_GATES
from teatree.agents.phase_blocks import phase_specific_lines
from teatree.core.gates.merge_quality_gate import build_merge_quality_contract
from teatree.core.models import Session, Task, Ticket
from teatree.core.review.critic_rubric import llm_items
from teatree.merge_critic.critic_contract import (
    merge_cleanliness_rules,
    merge_test_value_rules,
    mutant_table_lines,
    prior_rounds_block,
    unchanged_since_pass_block,
    verification_self_check,
)
from teatree.merge_gates.merge_gates import MERGE_TRANSITION
from tests._git_forge_fixtures import GitForge
from tests._merge_chain_fixtures import merge_verdict, planned_ticket

_HEAD = "d" * 40
_TESTS = "def test_a():\n    assert 1\n\n\ndef test_b():\n    assert 2\n"
_FIRST_ROUND = "tests/t.py::test_x REDUNDANT, pinned by tests/t.py::test_y"
_SECOND_ROUND = "tests/t.py::test_z is VACUOUS: asserts a constant"


class TestTheMergeContractRemembersTheRoundsOfItsOwnMergeRequest(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket(Ticket.State.REVIEW_REQUESTED)

    def test_the_contract_holds_every_prior_merge_verdicts_citation(self) -> None:
        merge_verdict(self.ticket, "a" * 40, test_value=f"FAIL: {_FIRST_ROUND}", cleanliness="x.py:3")
        merge_verdict(self.ticket, "b" * 40, test_value=f"FAIL: {_SECOND_ROUND}", cleanliness="x.py:3")

        contract = build_merge_quality_contract(self.ticket, _HEAD)

        assert prior_rounds_block(self.ticket, _HEAD) in contract
        for text in (_FIRST_ROUND, _SECOND_ROUND, "aaaaaaaa", "bbbbbbbb"):
            assert text in contract

    def test_a_ticket_with_no_earlier_round_says_so(self) -> None:
        assert "no earlier merge verdict" in build_merge_quality_contract(self.ticket, _HEAD)

    def test_the_core_rubric_question_stays_untouched(self) -> None:
        contract = build_merge_quality_contract(self.ticket, _HEAD)

        for item in llm_items(MERGE_TRANSITION):
            assert item.adversarial_question in contract


def _task(phase: str) -> Task:
    ticket = planned_ticket(Ticket.State.WORK_STARTED)
    return Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id=phase), phase=phase
    )


class TestTheBriefsCarryTheCriticsRulesWordForWord(TestCase):
    def setUp(self) -> None:
        self.contract = build_merge_quality_contract(planned_ticket(Ticket.State.REVIEW_REQUESTED), _HEAD)

    def test_every_rule_sentence_is_a_substring_of_the_critics_contract(self) -> None:
        sentences = [*merge_test_value_rules(), *merge_cleanliness_rules()]

        assert len(sentences) == 3
        for sentence in sentences:
            assert sentence in self.contract

    def test_the_coding_brief_carries_the_rules_and_the_mutant_table_step(self) -> None:
        brief = "\n".join(phase_specific_lines(_task("coding"), []))

        for sentence in (*merge_test_value_rules(), *merge_cleanliness_rules(), *mutant_table_lines()):
            assert sentence in brief
        assert "t3 teatree mutant_table measure" in brief
        assert "Each kept test must kill a mutant no other kept test kills." in brief
        assert "Delete a listed test unless its justification explains what no source mutant can express." in brief
        assert "merge requests on the factory's own repositories only" in brief
        assert "advisory" in brief
        assert "refuses a head" not in brief
        assert "must exit 0" not in brief

    def test_the_testing_brief_carries_the_rules_and_an_advisory_check(self) -> None:
        brief = "\n".join(phase_specific_lines(_task("testing"), []))

        for sentence in (*merge_test_value_rules(), *merge_cleanliness_rules(), *verification_self_check()):
            assert sentence in brief
        assert "t3 teatree mutant_table check" in brief
        assert "Each kept test must kill a mutant no other kept test kills." in brief
        assert "Delete a listed test unless its justification explains what no source mutant can express." in brief
        assert "merge requests on the factory's own repositories only" in brief
        assert "advisory" in brief
        assert "refuses a head" not in brief
        assert "must exit 0" not in brief

    def test_the_testing_brief_names_each_worker_owned_gate_and_still_fails_any_other_hook(self) -> None:
        brief = "\n".join(phase_specific_lines(_task("testing"), []))

        for script in TRUSTED_GATES:
            assert f"`{Path(script).stem}`" in brief
        assert "any other failing hook, at the commit, pre-push or manual stage, is a failed `tests_run` row" in brief

    def test_the_gates_the_brief_names_follow_the_workers_trusted_gates(self) -> None:
        with patch("teatree.merge_critic.critic_contract.TRUSTED_GATES", ("renamed-gate.sh",)):
            brief = "\n".join(phase_specific_lines(_task("testing"), []))

        assert "`renamed-gate`" in brief
        assert "refuse-push-to-foreign-mr" not in brief


class TestTheUnchangedSinceThePassList(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket(Ticket.State.REVIEW_REQUESTED)
        self.forge = GitForge(Path(self.enterContext(TemporaryDirectory())))
        self.merge_request = SimpleNamespace(compare=self.forge.compare, file_text=self.forge.file_text)

    def _block(self, merge_request: object | None = None) -> str:
        return unchanged_since_pass_block(merge_request or self.merge_request, self.ticket, self.head)  # ty: ignore[invalid-argument-type]

    def test_it_names_what_changed_since_the_last_round_that_passed_test_value(self) -> None:
        passed = self.forge.commit({"tests/test_a.py": _TESTS, "app.py": "x = 1\n"})
        merge_verdict(self.ticket, passed, test_value="tests/test_a.py::test_a", cleanliness="app.py:1")
        edited = _TESTS.replace("assert 2", "assert 3") + "\n\ndef test_c():\n    assert 4\n"
        self.head = self.forge.commit({"tests/test_a.py": edited, "app.py": "x = 2\n"})

        block = self._block()

        assert passed[:8] in block
        assert "tests/test_a.py::test_b" in block
        assert "tests/test_a.py::test_c" in block
        assert "tests/test_a.py::test_a" not in block
        assert "WHY-NEW" in block

    def test_it_says_when_no_round_passed_test_value(self) -> None:
        self.head = self.forge.commit({"tests/test_a.py": _TESTS})
        merge_verdict(self.ticket, "a" * 40, test_value=f"FAIL: {_FIRST_ROUND}", cleanliness="x.py:3")

        assert "no earlier round passed `test_value`" in self._block()

    def test_a_pass_at_the_head_under_review_is_not_an_earlier_round(self) -> None:
        self.head = self.forge.commit({"tests/test_a.py": _TESTS})
        merge_verdict(self.ticket, self.head, test_value="tests/test_a.py::test_a", cleanliness="x.py:3")

        assert "no earlier round passed `test_value`" in self._block()

    def test_a_forge_that_cannot_answer_is_unavailable_never_an_empty_list(self) -> None:
        passed = self.forge.commit({"tests/test_a.py": _TESTS})
        merge_verdict(self.ticket, passed, test_value="tests/test_a.py::test_a", cleanliness="app.py:1")
        self.head = self.forge.commit({"tests/test_a.py": _TESTS + "\n\ndef test_c():\n    assert 4\n"})

        def unreachable(*_args: object) -> dict[str, object]:
            msg = "forge down"
            raise RuntimeError(msg)

        block = self._block(SimpleNamespace(compare=unreachable, file_text=self.forge.file_text))

        assert "unavailable: RuntimeError: forge down" in block
        assert "no test is protected" in block

    def test_a_comparison_the_forge_timed_out_on_is_unavailable_never_an_empty_list(self) -> None:
        passed = self.forge.commit({"tests/test_a.py": _TESTS})
        merge_verdict(self.ticket, passed, test_value="tests/test_a.py::test_a", cleanliness="app.py:1")
        self.head = self.forge.commit({"tests/test_a.py": _TESTS + "\n\ndef test_c():\n    assert 4\n"})

        def timed_out(*_args: object) -> dict[str, object]:
            return {"commits": [], "diffs": [], "compare_timeout": True}

        block = self._block(SimpleNamespace(compare=timed_out, file_text=self.forge.file_text))

        assert "unavailable: TimeoutError" in block
        assert "Changed or added since" not in block
        assert "no test is protected" in block

    def test_a_missing_diff_list_is_unavailable_but_a_read_empty_list_is_protected(self) -> None:
        passed = self.forge.commit({"tests/test_a.py": _TESTS})
        merge_verdict(self.ticket, passed, test_value="tests/test_a.py::test_a", cleanliness="app.py:1")
        self.head = self.forge.commit({"app.py": "x = 1\n"})

        for response in ({}, {"diffs": None}, {"diffs": []}):

            def compare(*_args: object, response: dict[str, object] = response) -> dict[str, object]:
                return response

            block = self._block(SimpleNamespace(compare=compare, file_text=self.forge.file_text))

            if response.get("diffs") == []:
                assert "Changed or added since: none" in block
                assert "unavailable" not in block
            else:
                assert "unavailable: TypeError" in block
                assert "no test is protected" in block
