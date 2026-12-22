"""The fixer brief carries what a fixing agent needs to overrule it."""

from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.core.models import BranchUpdateAttempt, ConfigSetting, Task, Ticket, Worktree
from teatree.core.models.red_mr_fix_attempt import RedMrFixAttempt
from teatree.core.models.ticket_start_record import NEVER_KEY
from teatree.core.models.ticket_wanted_record import WantedVerdict, record_verdict
from teatree.core.push.factory_commit_identity import CommitIdentity, ship_as_factory
from teatree.loop.dispatch import dispatch
from teatree.loop.fix_dispatch import TRUST_THE_CODE_CLAUSE, FixerBrief, fix_reason
from teatree.loop.persistence import persist_agent_actions
from teatree.loop.scanners.base import ScanSignal
from teatree.utils.env import environ
from teatree.utils.run import run_checked
from tests._branch_repo_pair import BRANCH, commit, git, main_moves, make_repos
from tests.factories import planned_ticket

BOT = "Factory Bot <factory-bot@example.test>"
BOT_ENV = CommitIdentity.parse(BOT).env()

_PR = "https://github.com/souliane/teatree/pull/5870"
_HEAD = "50ce18cd4b1f3a9e8d7c6b5a4f3e2d1c0b9a8f7e"
_BASE = "6a6f05c3c1d2e3f4a5b6c7d8e9f0a1b2c3d4e5f6"
_FINDINGS = ("src/teatree/core/merge/execution.py:412 drops the base check", "there are 3 callers")


def _brief(*, base_sha: str = _BASE) -> FixerBrief:
    return FixerBrief(
        pr_url=_PR,
        head_sha=_HEAD,
        base_sha=base_sha,
        agent_type="debugging",
        escape="needs_user_input naming the conflicting paths",
        checkout_kind="ticket worktree on the PR head branch",
        findings=_FINDINGS,
    )


class TestFixerBriefRender:
    def test_the_brief_carries_the_trust_the_code_clause(self) -> None:
        assert TRUST_THE_CODE_CLAUSE in _brief().render()

    def test_the_brief_anchors_head_and_base_with_verified_at(self) -> None:
        text = _brief().render()
        assert f"verified at {_HEAD}" in text
        assert f"verified at {_BASE}" in text

    def test_the_brief_names_the_agent_type_escape_and_checkout_kind(self) -> None:
        text = _brief().render()
        assert "debugging" in text
        assert "needs_user_input naming the conflicting paths" in text
        assert "ticket worktree on the PR head branch" in text

    def test_the_brief_lists_the_findings_under_the_pr(self) -> None:
        text = _brief().render()
        assert _PR in text
        assert "execution.py:412 drops the base check" in text

    def test_a_blank_base_says_it_was_not_read_instead_of_dropping_the_anchor(self) -> None:
        text = _brief(base_sha="").render()
        assert f"verified at {_HEAD}" in text
        assert "PR base: not read; read it first." in text


URL = "https://gitlab.com/group/repo/-/merge_requests/40"


class TestTheTextCheckBriefQuotesTheRefusalAsOneCleanLine:
    def test_control_characters_line_breaks_and_secrets_never_reach_the_brief(self) -> None:
        refusal = "no '## Release note' section\n\x1b[31mwritten\x1b[0m\u202e for token glpat-AAAAAAAAAAAAAAAAAAAA"
        payload = {"fix_kind": RedMrFixAttempt.Kind.TEXT_CHECK, "refusal": refusal}

        brief = fix_reason(payload, "https://gitlab.example.com/group/repo/-/merge_requests/7")

        quoted = brief.rpartition("The check said: ")[2]
        assert "\n" not in quoted
        assert "\x1b" not in quoted
        assert "\u202e" not in quoted
        assert "glpat-AAAAAAAAAAAAAAAAAAAA" not in quoted
        assert quoted.startswith("no '## Release note' section written")


class TestConflictedMrIsUpdatedByCodeFirst(TestCase):
    origin: Path
    work: Path

    @pytest.fixture(autouse=True)
    def _repo_pair(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        self.origin, self.work = make_repos(tmp_path, monkeypatch)

    def _persist(self, head: str, *, hold: Callable[[Ticket], object] = lambda _ticket: None) -> list[Task]:
        ticket = planned_ticket(issue_url=URL, overlay="acme", role=Ticket.Role.AUTHOR, state=Ticket.State.PR_OPENED)
        Worktree.objects.create(
            ticket=ticket,
            overlay="acme",
            repo_path="group/repo",
            branch=BRANCH,
            extra={"worktree_path": str(self.work)},
        )
        hold(ticket)
        signal = ScanSignal(
            kind="my_pr.conflicted",
            summary=f"MR conflicts: {URL}",
            payload={"pr_url": URL, "head_sha": head, "fix_kind": RedMrFixAttempt.Kind.MERGE_CONFLICT},
        )
        actions = [action for action in dispatch([signal]) if action.kind == "agent"]
        with (
            patch("teatree.loop.fix_dispatch._live_head", return_value=head),
            patch("teatree.loop.own_mr_fix_rounds.overlap_refusal", return_value=None),
        ):
            return persist_agent_actions(actions)

    def test_a_clean_merge_mints_no_task_and_leaves_the_merge_commit_for_the_push_job(self) -> None:
        head = git(self.work, "rev-parse", "HEAD")
        main_moves(self.origin, "main-only.txt", "main\n")

        created = self._persist(head)

        assert created == []
        assert git(self.work, "rev-parse", "HEAD^1") == head
        assert BranchUpdateAttempt.objects.filter(slug="group/repo", pr_id=40, head_sha=head).count() == 1
        assert not RedMrFixAttempt.objects.exists()

    def _held_branch_stays(self, hold: Callable[[Ticket], object]) -> list[Task]:
        head = git(self.work, "rev-parse", "HEAD")
        main_moves(self.origin, "main-only.txt", "main\n")

        created = self._persist(head, hold=hold)

        assert git(self.work, "rev-parse", "HEAD") == head
        assert not BranchUpdateAttempt.objects.exists()
        return created

    def test_a_ticket_the_pre_start_check_holds_keeps_its_branch_as_it_is(self) -> None:
        verdict = WantedVerdict(verdict="WAIT_FOR", target="12", reason="ticket 12 lands first")

        assert self._held_branch_stays(lambda ticket: record_verdict(ticket, verdict)) == []

    def test_a_ticket_an_admin_answered_never_on_keeps_its_branch_as_it_is(self) -> None:
        never = {"by": "admin", "source": "card", "at": "2026-12-08T00:00:00+00:00"}

        self._held_branch_stays(lambda ticket: ticket.merge_extra(set_keys={NEVER_KEY: never}))

    def test_a_conflict_mints_one_task_whose_brief_carries_the_hunks(self) -> None:
        commit(self.work, "shared.txt", "branch edit\n")
        head = git(self.work, "rev-parse", "HEAD")
        main_moves(self.origin, "shared.txt", "main edit\n")

        created = self._persist(head)

        assert len(created) == 1
        assert "<<<<<<<" in created[0].execution_reason
        assert "main edit" in created[0].execution_reason
        assert git(self.work, "rev-parse", "HEAD") == head

    def _ship(self) -> str:
        heads = tuple(line.split("\t")[0] for line in git(self.work, "ls-remote", "--heads", "origin").splitlines())
        destination = git(self.work, "remote", "get-url", "--push", "origin")
        return ship_as_factory(self.work, tip="HEAD", held_tips=heads, destination=destination).refusal

    def test_the_merge_of_the_default_branch_is_the_factorys_and_ships_with_a_persons_commit_on_it_untouched(
        self,
    ) -> None:
        ConfigSetting.objects.set_value("factory_commit_identity", BOT)
        main_moves(self.origin, "main-only.txt", "a person's change\n")
        persons = git(self.origin, "rev-parse", "main")

        self._persist(git(self.work, "rev-parse", "HEAD"))

        assert self._ship() == ""
        assert git(self.work, "log", "-1", "--format=%an <%ae>|%cn <%ce>") == f"{BOT}|{BOT}"
        assert git(self.work, "rev-parse", "HEAD^2") == persons

    def test_a_persons_commit_on_the_branch_itself_is_still_refused(self) -> None:
        ConfigSetting.objects.set_value("factory_commit_identity", BOT)
        commit(self.work, "by-a-person.txt", "a person's change\n")
        main_moves(self.origin, "main-only.txt", "main\n")

        self._persist(git(self.work, "rev-parse", "HEAD"))

        refusal = self._ship()
        assert "1 commit(s) a person wrote" in refusal
        assert "edit by-a-person.txt" in refusal

    def test_a_merge_of_another_branch_carrying_a_persons_commit_is_still_refused(self) -> None:
        ConfigSetting.objects.set_value("factory_commit_identity", BOT)
        git(self.work, "checkout", "-b", "side")
        commit(self.work, "side.txt", "a person's change\n")
        git(self.work, "checkout", BRANCH)
        merge_side = ["git", "-C", str(self.work), "merge", "--no-ff", "--no-edit", "side"]
        run_checked(merge_side, env={**environ(), **BOT_ENV})

        refusal = self._ship()
        assert "1 commit(s) a person wrote" in refusal
        assert "edit side.txt" in refusal

    def test_a_forge_conflict_the_checkout_cannot_see_still_mints_the_task(self) -> None:
        head = git(self.work, "rev-parse", "HEAD")

        created = self._persist(head)

        assert len(created) == 1
        assert "<<<<<<<" not in created[0].execution_reason
