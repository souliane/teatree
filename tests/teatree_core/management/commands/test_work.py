"""``work status`` — the one verb that answers "lost, landed, or still relevant, and may it be removed?".

Real git under ``tmp_path`` and the real task store; only the forge, an unstoppable external, is stubbed.
"""

import json
from contextlib import AbstractContextManager
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.agents.one_shot import OneShotSpec
from teatree.agents.work_disposition_investigation import InvestigationCache, Investigator
from teatree.core.forge_pr_probe import PrProbe
from teatree.core.management.commands import work
from teatree.core.models import Session, Task, Ticket, Worktree
from teatree.core.work_disposition import facts
from tests._git_repo import run_git
from tests.teatree_core.work_disposition._repos import Scene


def _status(*args: str) -> tuple[list[dict], str]:
    out, err = StringIO(), StringIO()
    call_command("work", "status", *args, stdout=out, stderr=err)
    return (json.loads(out.getvalue()) if out.getvalue() else []), err.getvalue()


class WorkStatusCommandCase(TestCase):
    @pytest.fixture(autouse=True)
    def _scene(self, tmp_path: Path) -> None:
        self.scene = Scene(tmp_path)
        self.tmp = tmp_path

    def _no_open_mr(self) -> AbstractContextManager[object]:
        return patch.object(facts, "find_open_pr_for_branch", return_value=PrProbe.none())

    def test_a_squash_merged_branch_reads_landed_and_safe_with_both_witnesses_asked(self) -> None:
        self.scene.branch("feat/done", {"a.txt": "a\n"})
        self.scene.squash_merge("feat/done")

        with self._no_open_mr(), patch.object(facts, "forge_merged_tip_captured", return_value=False):
            rows, _ = _status("--path", self.scene.repo, "--branch", "feat/done", "--json")

        assert rows[0]["verdict"] == "LANDED"
        assert rows[0]["safe_to_remove"] is True
        assert rows[0]["proof"]

    def test_an_active_task_on_the_branch_makes_it_live(self) -> None:
        self.scene.branch("feat/busy", {"b.txt": "b\n"})
        self.scene.squash_merge("feat/busy")
        ticket = Ticket.objects.create(overlay="test")
        Worktree.objects.create(ticket=ticket, overlay="test", repo_path="work", branch="feat/busy")
        session = Session.objects.create(ticket=ticket)
        Task.objects.create(ticket=ticket, session=session, phase="coding", status=Task.Status.PENDING)

        with self._no_open_mr(), patch.object(facts, "forge_merged_tip_captured", return_value=False):
            rows, _ = _status("--path", self.scene.repo, "--branch", "feat/busy", "--json")

        assert rows[0]["verdict"] == "LIVE"
        assert rows[0]["safe_to_remove"] is False

    def test_all_branches_print_a_table_with_one_line_each_and_a_summary(self) -> None:
        self.scene.branch("feat/kept", {"k.txt": "k\n"})

        _, human = _status("--path", self.scene.repo, "--all", "--ask", "none")

        assert "feat/kept" in human
        assert "UNPUSHED-RELEVANT" in human
        assert "branch(es):" in human
        assert "safe to remove 0" in human

    def test_a_checkout_path_is_judged_by_what_it_holds(self) -> None:
        self.scene.branch("feat/slot", {"s.txt": "s\n"})
        checkout = self.tmp / "slot"
        run_git(self.scene.work, "worktree", "add", "-q", str(checkout), "feat/slot")

        rows, _ = _status("--path", str(checkout), "--ask", "none", "--json")

        assert rows[0]["branch"] == "feat/slot"
        assert rows[0]["verdict"] == "UNPUSHED-RELEVANT"

    def test_ask_ai_attaches_a_reading_to_the_ambiguous_branch_only(self) -> None:
        self.scene.branch("feat/half", {"kept.txt": "kept\n", "lost.txt": "only here\n"})
        self.scene.on_main({"kept.txt": "kept\n"}, "take half of it")
        cache = InvestigationCache(self.tmp / "cache")

        def fake_ask(_prompt: str, _spec: OneShotSpec) -> str:
            return '{"verdict": "UNPUSHED-RELEVANT", "confidence": "high", "not_in_main": ["lost.txt"]}'

        with patch.object(work, "Investigator", lambda: Investigator(ask=fake_ask, cache=cache)):
            rows, _ = _status(
                "--path", self.scene.repo, "--branch", "feat/half", "--ask", "none", "--ask", "ai", "--json"
            )

        assert rows[0]["investigation"]["verdict"] == "UNPUSHED-RELEVANT"
        assert rows[0]["safe_to_remove"] is False
