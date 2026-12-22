"""A resumed ticket branch takes its target in before any work, so the target's own fixes are never made again.

The story: a ticket branch was cut weeks ago with its fix. The default branch has fixed its CI file since. A run
resumes the branch; nothing the default branch already holds may be re-made, no admin is asked about a CI change the
ticket never made, and the merge request carries the ticket's change only.
"""

import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.agent_sandbox import bot_forge_read
from teatree.agents.dispatch_preflight import branch_currency_brief_lines
from teatree.core.forge_push_refs import BranchRef
from teatree.core.forge_push_verdict import PushFailure
from teatree.core.models import PullRequest, RedMrFixAttempt, Task, Ticket
from teatree.core.models.deferred_question import DeferredQuestion
from teatree.core.models.ticket_start_record import NEVER_KEY
from teatree.core.models.ticket_status import PR_OPEN_HOLD_KEY
from teatree.core.models.ticket_wanted_record import WantedVerdict, overrule, record_verdict
from teatree.core.worktree.branch_owner import worktree_repo_slug
from teatree.core.worktree.ticket_branch import merge_the_target_in
from teatree.seam_default import overlay_settings
from teatree.started_tickets import push_seam
from teatree.utils.git_forge import ForgeGit
from teatree.utils.run import CommandFailedError
from teatree.utils.target_merge import BranchUpdate, fetch_target, merge_fetched_target
from tests._forge_rules_git_kit import CI_FILE, RULED_URL, Forge, build_forge, forge_api_base, report_the_forge_address
from tests.factories import TaskFactory, TicketFactory, WorktreeFactory

BRANCH = "factory/7-fix-x"
RULED = RULED_URL.removeprefix("https://gitlab.com/").removesuffix(".git")
OLD_CI = "stages: [build]\nsonar: old\na: 1\nb: 2\nc: 3\nd: 4\ne: 5\n"
FIXED_CI = OLD_CI.replace("sonar: old", "sonar: new")


class _ResumedBranch(TestCase):
    """A ticket branch cut from an old default branch, with the ticket's fix; the default branch moved on since."""

    @pytest.fixture(autouse=True)
    def _git_names_the_forge_address(self, monkeypatch: pytest.MonkeyPatch) -> None:
        report_the_forge_address(monkeypatch)

    def setUp(self) -> None:
        super().setUp()
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.forge = forge = build_forge(root)
        self.enterContext(patch.dict(os.environ, forge.env))
        self.enterContext(patch.object(overlay_settings, "GITLAB_URL", f"{forge_api_base()}/{forge.table}/api/v4"))
        self.enterContext(patch.object(bot_forge_read, "factory_bot_token", lambda: "a-bot-token"))
        forge.commit(CI_FILE, OLD_CI, "the pipeline as it was")
        forge.git("push", "-q", "origin", "master")
        forge.checkout_new(BRANCH)
        forge.commit("src/fix.py", "fixed = True\n", "the ticket's fix")
        forge.git("push", "-q", "origin", BRANCH)
        self.ticket = TicketFactory(role=Ticket.Role.AUTHOR, repos=[RULED])
        WorktreeFactory(ticket=self.ticket, repo_path=RULED, branch=BRANCH, extra={"worktree_path": str(forge.clone)})

    def default_branch_fixes_its_ci_file(self) -> None:
        self.forge.git("checkout", "-q", "master")
        self.forge.commit(CI_FILE, FIXED_CI, "the default branch's own CI fix")
        self.forge.git("push", "-q", "origin", "master")
        self.forge.git("checkout", "-q", BRANCH)

    def resume(self, phase: str = "coding") -> None:
        self.ticket.tasks.update(status=Task.Status.COMPLETED)
        merge_the_target_in(TaskFactory(ticket=self.ticket, phase=phase))

    def head(self) -> str:
        return self.forge.git("rev-parse", "HEAD")

    def look_before_the_push(self) -> push_seam.PushVerdict:
        clone = str(self.forge.clone)
        looked = push_seam.looked_at(clone, BranchRef(BRANCH))
        if looked.failure:
            return looked
        return push_seam.ci_definition_verdict(ForgeGit(clone), BranchRef(BRANCH, commit=self.head()))

    def merge_request_files(self) -> list[str]:
        self.forge.git("fetch", "-q", "origin", "master")
        base = self.forge.git("merge-base", "origin/master", "HEAD")
        return self.forge.git("diff", "--name-only", base, "HEAD").splitlines()

    def asked_about_the_ci_definition(self) -> bool:
        self.ticket.refresh_from_db()
        return DeferredQuestion.objects.exists() or PR_OPEN_HOLD_KEY in (self.ticket.extra or {})


class TestTheOwnersStory(_ResumedBranch):
    def test_the_resumed_branch_holds_the_fix_so_its_check_passes_and_nothing_is_made_again(self) -> None:
        self.default_branch_fixes_its_ci_file()

        self.resume()

        assert (self.forge.clone / CI_FILE).read_text(encoding="utf-8") == FIXED_CI
        self.forge.commit("tests/test_fix.py", "def test_fixed():\n    assert True\n", "the ticket's test")
        own = self.forge.git("log", "--no-merges", "--format=%s", "origin/master..HEAD").splitlines()
        assert own == ["the ticket's test", "the ticket's fix"]
        assert not self.forge.git("log", "--no-merges", "--format=%h", "origin/master..HEAD", "--", CI_FILE)

    def test_no_admin_is_asked_and_the_merge_request_holds_the_tickets_change_only(self) -> None:
        self.default_branch_fixes_its_ci_file()
        self.resume()
        self.forge.commit("tests/test_fix.py", "def test_fixed():\n    assert True\n", "the ticket's test")

        verdict = self.look_before_the_push()

        assert verdict.failure is PushFailure.NONE, verdict.detail
        assert not verdict.push_option
        assert not self.asked_about_the_ci_definition()
        assert self.merge_request_files() == ["src/fix.py", "tests/test_fix.py"]

    def test_a_branch_the_old_factory_gave_a_copy_of_the_fix_loses_it_from_the_merge_request_on_resume(self) -> None:
        self.default_branch_fixes_its_ci_file()
        self.forge.commit(CI_FILE, FIXED_CI, "the default branch's fix, made again")

        self.resume()

        assert self.look_before_the_push().failure is PushFailure.NONE
        assert not self.asked_about_the_ci_definition()
        assert self.merge_request_files() == ["src/fix.py"]

    def test_a_copy_of_a_fix_the_default_branch_holds_asks_nobody_even_before_the_branch_is_resumed(self) -> None:
        self.default_branch_fixes_its_ci_file()
        self.forge.git("checkout", "-q", "master")
        self.forge.commit(CI_FILE, FIXED_CI.replace("e: 5", "e: 6"), "the default branch moves on")
        self.forge.git("push", "-q", "origin", "master")
        self.forge.git("checkout", "-q", BRANCH)
        self.forge.commit(CI_FILE, FIXED_CI, "the default branch's fix, made again")

        verdict = self.look_before_the_push()

        assert verdict.failure is PushFailure.NONE, verdict.detail
        assert not self.asked_about_the_ci_definition()

    def test_control_a_ci_change_of_the_branch_itself_is_still_put_to_an_admin(self) -> None:
        self.default_branch_fixes_its_ci_file()
        self.resume()
        self.forge.commit(CI_FILE, FIXED_CI.replace("a: 1", "a: 2"), "the branch's own CI change")

        verdict = self.look_before_the_push()

        assert verdict.failure is PushFailure.NONE
        assert verdict.push_option
        assert self.asked_about_the_ci_definition()


class TestTheMergeOnStart(_ResumedBranch):
    def test_a_conflict_is_left_to_the_run_with_the_checkout_as_it_was_and_named_in_its_brief(self) -> None:
        self.forge.git("checkout", "-q", "master")
        self.forge.commit("src/fix.py", "fixed = False\n", "the default branch edits the same line")
        self.forge.git("push", "-q", "origin", "master")
        self.forge.git("checkout", "-q", BRANCH)
        before = self.head()
        task = TaskFactory(ticket=self.ticket, phase="coding")

        merge_the_target_in(task)

        assert self.head() == before
        assert not (self.forge.clone / ".git" / "MERGE_HEAD").exists()
        assert not self.forge.git("status", "--porcelain")
        brief = "\n".join(branch_currency_brief_lines(task))
        assert "CONFLICTS on: src/fix.py" in brief
        assert "git merge --no-edit origin/master" in brief
        assert "NEVER rebase" in brief

    def test_a_held_tickets_branch_is_not_touched_until_an_admin_overrules_the_check(self) -> None:
        self.default_branch_fixes_its_ci_file()
        before = self.head()
        record_verdict(self.ticket, WantedVerdict(verdict="WAIT_FOR", target="12", reason="ticket 12 lands first"))

        self.resume()

        assert self.head() == before
        overrule(self.ticket, by="admin")
        self.resume()
        assert (self.forge.clone / CI_FILE).read_text(encoding="utf-8") == FIXED_CI

    def test_a_ticket_an_admin_answered_never_on_keeps_its_branch_as_it_is(self) -> None:
        self.default_branch_fixes_its_ci_file()
        before = self.head()
        self.ticket.merge_extra(set_keys={NEVER_KEY: {"by": "admin", "source": "card", "at": "2026-12-08T00:00Z"}})

        self.resume()

        assert self.head() == before

    def test_a_target_that_cannot_be_fetched_leaves_the_branch_and_the_run_goes_on(self) -> None:
        self.default_branch_fixes_its_ci_file()
        before = self.head()
        self.forge.git("remote", "set-url", "origin", str(self.forge.root / "gone.git"))

        self.resume()

        assert self.head() == before

    def test_a_git_failure_on_the_way_leaves_the_branch_and_the_run_goes_on(self) -> None:
        self.default_branch_fixes_its_ci_file()
        before = self.head()
        failures = (
            patch("teatree.core.worktree.ticket_branch.fetch_target", side_effect=OSError("no space left")),
            patch("teatree.utils.git.rev_count", side_effect=CommandFailedError(["git"], 128, "", "bad range")),
        )

        for failure in failures:
            with self.subTest(failure=failure.attribute), failure:
                self.resume()
            assert self.head() == before

    def test_a_row_with_no_checkout_is_passed_over_and_the_tickets_checkout_still_merges(self) -> None:
        self.default_branch_fixes_its_ci_file()
        WorktreeFactory(ticket=self.ticket, branch="factory/7-elsewhere", extra={})

        self.resume()

        assert (self.forge.clone / CI_FILE).read_text(encoding="utf-8") == FIXED_CI

    def _open_merge_request(self) -> str:
        slug = worktree_repo_slug(self.ticket.worktrees.get(branch=BRANCH))
        url = f"https://gitlab.com/{slug}/-/merge_requests/7"
        PullRequest.objects.create(ticket=self.ticket, url=url, repo=slug, iid="7")
        return url

    def test_a_head_a_colleague_approved_takes_no_target_until_the_owner_orders_it(self) -> None:
        self.default_branch_fixes_its_ci_file()
        self._open_merge_request()
        before = self.head()

        with patch("teatree.core.review.approved_head.colleague_approved", return_value="a-colleague"):
            self.resume()
            assert self.head() == before
            with patch("teatree.core.review.approved_head.owner_order", return_value=object()):
                self.resume()

        assert (self.forge.clone / CI_FILE).read_text(encoding="utf-8") == FIXED_CI

    def test_a_merge_conflict_on_the_approved_head_takes_the_target(self) -> None:
        self.default_branch_fixes_its_ci_file()
        url = self._open_merge_request()
        RedMrFixAttempt.objects.create(pr_url=url, head_sha=self.head(), kind=RedMrFixAttempt.Kind.MERGE_CONFLICT)

        with patch("teatree.core.review.approved_head.colleague_approved", return_value="a-colleague"):
            self.resume()

        assert (self.forge.clone / CI_FILE).read_text(encoding="utf-8") == FIXED_CI

    def test_a_fix_the_merge_does_not_need_the_target_for_takes_no_target_onto_the_approved_head(self) -> None:
        self.default_branch_fixes_its_ci_file()
        url = self._open_merge_request()
        RedMrFixAttempt.objects.create(pr_url=url, head_sha=self.head(), kind=RedMrFixAttempt.Kind.REVIEW_FINDINGS)
        before = self.head()

        with patch("teatree.core.review.approved_head.colleague_approved", return_value="a-colleague"):
            self.resume()

        assert self.head() == before

    def test_an_approval_that_cannot_be_read_takes_no_target(self) -> None:
        self.default_branch_fixes_its_ci_file()
        self._open_merge_request()
        before = self.head()

        with patch("teatree.core.review.approved_head.colleague_approved", side_effect=RuntimeError("forge down")):
            self.resume()

        assert self.head() == before

    def test_a_branch_already_current_gets_no_commit(self) -> None:
        before = self.head()

        self.resume()

        assert self.head() == before

    def test_only_a_run_that_works_on_an_authors_clean_branch_merges(self) -> None:
        self.default_branch_fixes_its_ci_file()
        before = self.head()

        for phase in ("reviewing", "shipping", "planning"):
            with self.subTest(phase=phase):
                self.resume(phase)
                assert self.head() == before
        (self.forge.clone / "draft.txt").write_text("not committed\n", encoding="utf-8")
        self.resume()
        assert self.head() == before
        (self.forge.clone / "draft.txt").unlink()
        self.ticket.role = Ticket.Role.REVIEWER
        self.ticket.save(update_fields=["role"])
        self.resume()
        assert self.head() == before

    def test_every_run_that_works_on_the_branch_merges(self) -> None:
        for phase in ("coding", "testing", "debugging"):
            with self.subTest(phase=phase):
                self.forge.git("checkout", "-q", "master")
                self.forge.commit(f"src/{phase}.py", "moved = True\n", f"the default branch moves on before {phase}")
                self.forge.git("push", "-q", "origin", "master")
                self.forge.git("checkout", "-q", BRANCH)

                self.resume(phase)

                assert self.forge.git("rev-list", "--count", "HEAD..origin/master") == "0"
                assert (self.forge.clone / f"src/{phase}.py").exists()


def test_a_merge_that_conflicts_is_aborted_and_returns_its_hunks(tmp_path: Path) -> None:
    forge = build_forge(tmp_path)
    forge.checkout_new("work")
    forge.commit("src/a.py", "a = 2\n")
    forge.git("checkout", "-q", "master")
    forge.commit("src/a.py", "a = 3\n")
    forge.git("checkout", "-q", "work")
    before = forge.git("rev-parse", "HEAD")

    with patch.dict(os.environ, forge.env):
        update = merge_fetched_target(str(forge.clone), "master")

    assert update.head == ""
    assert "src/a.py" in update.conflict
    assert forge.git("rev-parse", "HEAD") == before
    assert not (forge.clone / ".git" / "MERGE_HEAD").exists()


def test_a_clean_merge_returns_the_merged_head(tmp_path: Path) -> None:
    forge: Forge = build_forge(tmp_path)
    forge.checkout_new("work")
    forge.commit("src/b.py", "b = 1\n")
    forge.git("checkout", "-q", "master")
    forge.commit("src/c.py", "c = 1\n")
    forge.git("checkout", "-q", "work")

    with patch.dict(os.environ, forge.env):
        update = merge_fetched_target(str(forge.clone), "master")

    assert update == BranchUpdate(head=forge.git("rev-parse", "HEAD"))
    assert forge.git("rev-parse", "HEAD^2") == forge.git("rev-parse", "master")


def test_no_target_is_fetched_while_the_fetch_address_names_another_repository(tmp_path: Path) -> None:
    forge = build_forge(tmp_path)
    other = tmp_path / "other.git"
    forge.git("init", "-q", "--bare", "-b", "master", str(other))
    forge.git("push", "-q", str(other), "HEAD:refs/heads/master")
    forge.git("remote", "set-url", "origin", str(other))
    forge.git("remote", "set-url", "--push", "origin", RULED_URL)

    with patch.dict(os.environ, forge.env):
        assert not fetch_target(str(forge.clone), "origin/master")
        forge.git("remote", "set-url", "--delete", "--push", "origin", RULED_URL)
        assert fetch_target(str(forge.clone), "origin/master")
