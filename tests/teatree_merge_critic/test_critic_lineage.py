import subprocess
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.db import connection
from django.test import TestCase

from teatree.core.gates.merge_quality_gate import build_merge_quality_contract
from teatree.core.models import CriticVerdict, Ticket, Worktree
from teatree.core.models.critic_verdict import CriticEvidenceUnavailableError
from teatree.merge_critic.critic_contract import unchanged_since_pass_block
from teatree.utils import git
from tests._git_forge_fixtures import GitForge
from tests._merge_chain_fixtures import CRITIC, merge_verdict, planned_ticket

_FAILED = "FAIL: app.py:1 duplicates the helper in util.py"
_PASSED = "tests/test_app.py::test_x"


class _Branches(TestCase):
    def setUp(self) -> None:
        self.ticket = planned_ticket(Ticket.State.REVIEW_REQUESTED)
        self.forge = GitForge(Path(self.enterContext(TemporaryDirectory())))
        self.forge.commit({"app.py": "x = 0\n"}, "base")
        self.publish_main()
        self.worktree = Worktree.objects.create(
            ticket=self.ticket,
            overlay="t3-teatree",
            repo_path="example-factory",
            branch="mr",
            extra={"worktree_path": str(self.forge.root)},
        )

    def publish_main(self) -> None:
        subprocess.run(
            ["git", "-C", str(self.forge.root), "update-ref", "refs/remotes/origin/main", "main"], check=True
        )

    def fail_cleanliness_at(self, head: str) -> CriticVerdict:
        return merge_verdict(self.ticket, head, test_value=_PASSED, cleanliness=_FAILED)

    def record(self, head: str, *resolved: str) -> CriticVerdict:
        cleanliness: dict[str, object] = {"slug": "cleanliness", "status": "pass", "citation": "app.py:1"}
        if resolved:
            cleanliness["resolutions"] = [
                {"finding_id": finding, "status": "fixed", "citation": "app.py:1"} for finding in resolved
            ]
        items = [{"slug": "test_value", "status": "pass", "citation": _PASSED}, cleanliness]
        return CriticVerdict.record_from_envelope(
            ticket=self.ticket,
            transition="merge",
            head_sha=head,
            envelope={"grader_identity": CRITIC, "items": items},
        )

    def verdict_heads(self) -> list[str]:
        return list(CriticVerdict.objects.filter(ticket=self.ticket).order_by("pk").values_list("head_sha", flat=True))


class _TwoMergeRequests(_Branches):
    """The first merge request is squash-merged into main; the second is cut from main afterwards."""

    def setUp(self) -> None:
        super().setUp()
        self.forge.checkout("first", new=True)
        self.first = self.forge.commit({"app.py": "x = 1\n"}, "first merge request")
        self.forge.checkout("main")
        self.forge.commit({"app.py": "x = 1\n"}, "squash of the first merge request")
        self.publish_main()
        self.forge.checkout("second", new=True)
        self.second = self.forge.commit({"app.py": "x = 2\n"}, "second merge request")


class _ReworkedMergeRequest(_Branches):
    def setUp(self) -> None:
        super().setUp()
        self.forge.checkout("mr", new=True)
        self.old = self.forge.commit({"app.py": "x = 1\n"}, "first push")
        self.new = self.forge.commit({"app.py": "x = 2\n"}, "after the fix round")
        self.old_finding = f"{self.old}:cleanliness:0"


class TestAnotherMergeRequestsOldFindingsDoNotBlock(_TwoMergeRequests):
    def test_a_verdict_at_the_second_merge_requests_head_records_without_resolving_the_first_ones_findings(
        self,
    ) -> None:
        self.fail_cleanliness_at(self.first)

        self.record(self.second)

        assert self.verdict_heads() == [self.first, self.second]

    def test_the_first_merge_requests_pass_does_not_protect_the_second_ones_tests(self) -> None:
        merge_verdict(self.ticket, self.first, test_value=_PASSED, cleanliness="app.py:1")
        merge_request = SimpleNamespace(compare=self.forge.compare, file_text=self.forge.file_text)

        block = unchanged_since_pass_block(merge_request, self.ticket, self.second)  # ty: ignore[invalid-argument-type]

        assert "no earlier round passed `test_value`" in block

    def test_the_brief_is_a_first_pass_that_names_none_of_the_first_merge_requests_heads(self) -> None:
        self.fail_cleanliness_at(self.first)

        contract = build_merge_quality_contract(self.ticket, self.second)

        assert "FIRST PASS" in contract
        assert self.first[:8] not in contract


class TestAMergeRequestMergedWithAMergeCommitIsNotThePreviousRound(_Branches):
    def test_its_head_is_reachable_from_both_main_and_the_new_head(self) -> None:
        self.forge.checkout("first", new=True)
        first = self.forge.commit({"app.py": "x = 1\n"}, "first merge request")
        self.forge.checkout("main")
        self.forge.merge_resolving("first", {})
        self.publish_main()
        self.forge.checkout("second", new=True)
        second = self.forge.commit({"app.py": "x = 2\n"}, "second merge request")
        self.fail_cleanliness_at(first)

        self.record(second)

        assert self.verdict_heads() == [first, second]


class TestAReworkedMergeRequestResolvesItsOwnFindings(_ReworkedMergeRequest):
    def test_a_verdict_without_the_failed_items_full_id_is_refused_naming_that_id(self) -> None:
        self.fail_cleanliness_at(self.old)

        for resolved in ((), ("cleanliness",)):
            with self.subTest(resolved=resolved), pytest.raises(CriticEvidenceUnavailableError) as refused:
                self.record(self.new, *resolved)
            assert self.old_finding in str(refused.value)

        assert self.verdict_heads() == [self.old]

    def test_citing_the_full_id_as_fixed_records(self) -> None:
        self.fail_cleanliness_at(self.old)

        self.record(self.new, self.old_finding)

        assert self.verdict_heads() == [self.old, self.new]

    def test_main_merged_into_the_branch_still_demands_the_old_findings(self) -> None:
        self.fail_cleanliness_at(self.old)
        self.forge.checkout("main")
        self.forge.commit({"other.py": "y = 1\n"}, "unrelated change on main")
        self.publish_main()
        self.forge.checkout("mr")
        merged = self.forge.merge_resolving("main", {})

        with pytest.raises(CriticEvidenceUnavailableError, match=self.old_finding):
            self.record(merged)

    def test_the_brief_prints_every_id_the_check_demands_in_a_line_telling_the_critic_to_copy_it(self) -> None:
        self.fail_cleanliness_at(self.old)

        contract = build_merge_quality_contract(self.ticket, self.new)

        lines = contract.splitlines()
        line = next(line for line in lines if line.startswith("FINDING IDS TO RESOLVE"))
        assert "finding_id" in line
        assert f"- cleanliness: {self.old_finding}" in lines

    def test_a_failed_item_with_points_prints_each_point_id(self) -> None:
        points = [{"kind": "blocking", "file": "app.py", "line": 1, "summary": "duplicates util.py"}]
        CriticVerdict.record_from_envelope(
            ticket=self.ticket,
            transition="merge",
            head_sha=self.old,
            envelope={
                "grader_identity": CRITIC,
                "items": [
                    {"slug": "test_value", "status": "pass", "citation": _PASSED},
                    {"slug": "cleanliness", "status": "fail", "citation": "app.py:1", "points": points},
                ],
            },
        )

        lines = build_merge_quality_contract(self.ticket, self.new).splitlines()

        assert f"- cleanliness: {self.old}:cleanliness:1" in lines
        assert f"- cleanliness: {self.old}:cleanliness:0" not in lines


class TestAnUnreadableLineageFallsBackToTheNewestVerdictAtAnyOtherHead(_TwoMergeRequests):
    def _each_unreadable_shape(self) -> list[tuple[str, Callable[[], str]]]:
        def no_worktree() -> str:
            self.worktree.delete()
            return self.second

        def head_the_checkout_lacks() -> str:
            return "f" * 40

        return [("no worktree on disk", no_worktree), ("a head the worktree does not hold", head_the_checkout_lacks)]

    def test_the_check_demands_that_verdicts_ids(self) -> None:
        self.fail_cleanliness_at(self.first)

        for label, shape in self._each_unreadable_shape():
            with (
                self.subTest(label),
                pytest.raises(CriticEvidenceUnavailableError, match=f"{self.first}:cleanliness:0"),
            ):
                self.record(shape())

    def test_the_brief_says_the_lineage_could_not_be_read_why_and_prints_that_verdicts_ids(self) -> None:
        self.fail_cleanliness_at(self.first)
        self.worktree.delete()

        lines = build_merge_quality_contract(self.ticket, self.second).splitlines()

        assert any(line.startswith("LINEAGE UNREADABLE (no ticket worktree on disk)") for line in lines)
        assert f"- cleanliness: {self.first}:cleanliness:0" in lines


class TestTheLineageIsReadOutsideTheTransaction(_ReworkedMergeRequest):
    def test_no_git_call_the_check_makes_runs_inside_the_record_transaction(self) -> None:
        self.fail_cleanliness_at(self.old)
        outside = len(connection.savepoint_ids)
        savepoints: list[int] = []
        real_run = git.run_strict

        def spy(*, repo: str = ".", args: list[str]) -> str:
            savepoints.append(len(connection.savepoint_ids))
            return real_run(repo=repo, args=args)

        with patch.object(git, "run_strict", spy):
            self.record(self.new, self.old_finding)

        assert savepoints
        assert set(savepoints) == {outside}
