from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.test import SimpleTestCase

from teatree.agents.coding_prompt import _coding_phase_directive, _testing_phase_lines
from teatree.cli.push import push
from teatree.core.invocation_cwd import operator_cwd
from teatree.core.models import Worktree
from teatree.core.overlay_loader import get_overlay
from teatree.core.runners.ship import ShipExecutor
from teatree.seam_default.credentials import FACTORY_OVERLAY

_RETENTION_RULE = "Each kept test must kill a mutant no other kept test kills."
_SELF_CHECK = "MERGE CRITIC SELF-CHECK for the tested head"


class _PushStopped(Exception):  # noqa: N818 — a sentinel the test raises to end the push after the advisory
    pass


class _FirstPassCase(SimpleTestCase):
    def setUp(self) -> None:
        self.review = get_overlay(FACTORY_OVERLAY)

    def without_the_hook(self, name: str):
        return patch.object(self.review, name, None)


class TestTheTestingBriefCarriesTheMergeCriticsRules(_FirstPassCase):
    def lines(self) -> str:
        return "\n".join(_testing_phase_lines(MagicMock()))

    def test_the_self_check_of_the_overlay_closes_the_brief(self) -> None:
        assert _SELF_CHECK in self.lines()
        assert _RETENTION_RULE in self.lines()

    def test_core_adds_nothing_when_no_overlay_answers(self) -> None:
        with self.without_the_hook("verification_self_check"):
            assert _SELF_CHECK not in self.lines()


class TestTheCodingDirectiveCarriesTheTestRetentionRule(_FirstPassCase):
    def test_the_overlay_self_check_follows_the_exhaustive_test_value_rule(self) -> None:
        assert _RETENTION_RULE in "\n".join(_coding_phase_directive())

    def test_core_adds_nothing_when_no_overlay_answers(self) -> None:
        with self.without_the_hook("coding_self_check"):
            assert _RETENTION_RULE not in "\n".join(_coding_phase_directive())


class TestAPushWarnsAboutAHeadWhoseAddedTestsTheMutantTableLists(_FirstPassCase):
    def push_command(self) -> None:
        with patch("teatree.core.forge_push.push_branch", side_effect=_PushStopped), pytest.raises(_PushStopped):
            push(Path("repo"), "origin", "feature", force_with_lease=False, json_output=False)

    def ship_executor_push(self) -> None:
        executor = object.__new__(ShipExecutor)
        with (
            patch("teatree.core.runners.ship.local_tip", return_value="a" * 40),
            patch.object(ShipExecutor, "_check_branch_currency", return_value="stop here"),
        ):
            checkout = Worktree(repo_path="/work/repo", branch="feature")
            executor._push_and_open(MagicMock(), MagicMock(), MagicMock(), checkout)

    def test_t3_push_asks_the_overlay_to_warn_before_it_pushes(self) -> None:
        warn = MagicMock()
        with patch.object(self.review, "warn_before_push", warn):
            self.push_command()

        warn.assert_called_once_with(repo=str(operator_cwd() / Path("repo")), remote="origin", branch="feature")

    def test_the_ship_executor_asks_the_overlay_to_warn_before_it_pushes(self) -> None:
        warn = MagicMock()
        with patch.object(self.review, "warn_before_push", warn):
            self.ship_executor_push()

        warn.assert_called_once_with(repo="/work/repo", remote="origin", branch="feature")

    def test_core_pushes_without_a_warning_when_no_overlay_answers(self) -> None:
        with (
            self.without_the_hook("warn_before_push"),
            patch("teatree.mutant_table.push_advisory.warn_before_push") as advisory,
        ):
            self.push_command()
            self.ship_executor_push()

        advisory.assert_not_called()

    def test_the_hook_hands_the_push_to_the_overlays_advisory(self) -> None:
        with patch("teatree.mutant_table.push_advisory.warn_before_push") as advisory:
            self.review.warn_before_push(repo="/work/repo", remote="origin", branch="feature")

        advisory.assert_called_once_with(repo="/work/repo", remote="origin", branch="feature")
