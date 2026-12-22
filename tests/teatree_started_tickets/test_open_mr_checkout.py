"""A testing, e2e or reviewing run opens on the open merge request head, and a bypass recorded there then counts.

Real git under a temporary origin that publishes the merge request head ref, and a real ticket checkout cloned from it.
Only the forge's answer to "what is the head" is a double. The wiring test drives ``run_agent`` with the harness
replaced by a double that records its opening, so a correct but unwired guard fails there.
"""

import os
import subprocess
from collections.abc import Mapping
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import MagicMock, patch

import pytest

from teatree.agents import harness as harness_mod
from teatree.agents import open_mr_checkout as guard
from teatree.agents import runner as runner_mod
from teatree.agents import skill_assurance as skill_assurance_mod
from teatree.agents import skill_injection as skill_injection_mod
from teatree.agents.runner import run_agent
from teatree.core.modelkit.forge_readability import LiveHeadRead
from teatree.core.models import E2EBypassApproval, PullRequest, Session, Task, TaskAttempt, Ticket, Worktree
from teatree.core.models.e2e_task_target import E2eTaskTarget
from teatree.core.models.ticket_e2e_heads import e2e_bypass_recorded
from teatree.core.models.ticket_retest import TESTED_HEAD_KEY
from teatree.core.worktree.checkout_state import checkout_state
from teatree.forge_writer.rules.push_arguments import wip_refs
from teatree.skill_support import index as skill_index
from teatree.started_tickets import interrupted_push
from teatree.utils.url_slug import pr_ref_from_url
from tests._declared_repos import declaring, entry
from tests._fake_gitlab_merge_request import FakeMergeRequest
from tests._merge_chain_fixtures import planned_ticket
from tests._published_e2e_requests import SELF_MANAGED_SERVER, PublishedE2eRequests, on_server
from tests._test_home import home_under

SLUG = "example-group/example-client"
MR_ID = 9001
MR_URL = f"https://gitlab.com/{SLUG}/-/merge_requests/{MR_ID}"
SELF_MANAGED_MR_URL = f"https://gitlab.example.test/{SLUG}/-/merge_requests/{MR_ID}"
ISSUE_URL = f"https://gitlab.com/{SLUG}/-/work_items/86"
FORGE_URL = f"https://gitlab.com/{SLUG}.git"
VISIBLE = "libs/feature/src/lib/page.ts"
PASSED_TESTS = {"tests_run": [{"name": "suite", "passed": True}], "tests_passed": 1}
GIT_ENV = {
    **{key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_SYSTEM": os.devnull,
}


def _git(repo: Path, *args: str, env: Mapping[str, str] = GIT_ENV) -> str:
    done = subprocess.run(["git", "-C", str(repo), *args], check=True, capture_output=True, text=True, env=env)
    return done.stdout.strip()


class _MergeRequestRepo:
    """A bare origin publishing the merge request head and its branch, and the ticket's checkout of that branch."""

    def __init__(self, root: Path) -> None:
        self.origin = root / "origin.git"
        self._seed = root / "seed"
        self.work = root / "work"
        self.home = home_under(root)
        (self.home / ".gitconfig").write_text(f'[url "{self.origin}"]\n\tinsteadOf = {FORGE_URL}\n', encoding="utf-8")
        self.forge_env = {**GIT_ENV, "GIT_CONFIG_GLOBAL": str(self.home / ".gitconfig")}
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(self.origin)], check=True, env=GIT_ENV)
        subprocess.run(["git", "init", "-q", "-b", "feat", str(self._seed)], check=True, env=GIT_ENV)
        self._configure(self._seed)
        _git(self._seed, "remote", "add", "origin", str(self.origin))
        (self._seed / "README.txt").write_text("base\n", encoding="utf-8")
        _git(self._seed, "add", "README.txt")
        _git(self._seed, "commit", "-q", "-m", "base")
        _git(self._seed, "push", "-q", "origin", "HEAD:refs/heads/main")
        self.head = self.publish("first mr head")
        subprocess.run(["git", "clone", "-q", "-b", "feat", str(self.origin), str(self.work)], check=True, env=GIT_ENV)
        self._configure(self.work)
        _git(self.work, "config", "remote.origin.url", FORGE_URL)
        _git(self.work, "config", "teatree.targetBranch", "refs/heads/main")

    @staticmethod
    def _configure(repo: Path) -> None:
        _git(repo, "config", "user.name", "t")
        _git(repo, "config", "user.email", "t@example.test")

    def publish(self, subject: str) -> str:
        """Push a new commit as the head of the merge request, from somewhere other than the checkout."""
        page = self._seed / VISIBLE
        page.parent.mkdir(parents=True, exist_ok=True)
        page.write_text(f"{subject}\n", encoding="utf-8")
        _git(self._seed, "add", VISIBLE)
        _git(self._seed, "commit", "-q", "-m", subject)
        _git(self._seed, "push", "-q", "-f", "origin", f"HEAD:refs/merge-requests/{MR_ID}/head", "HEAD:refs/heads/feat")
        self.head = _git(self._seed, "rev-parse", "HEAD")
        return self.head

    def commit_locally(self, name: str, *, pushed_as: str = "") -> str:
        """Commit in the checkout; with *pushed_as* the commit also exists on origin under that branch."""
        (self.work / name).write_text(name, encoding="utf-8")
        _git(self.work, "add", name)
        _git(self.work, "commit", "-q", "-m", name)
        if pushed_as:
            _git(self.work, "push", "-q", "origin", f"HEAD:refs/heads/{pushed_as}", env=self.forge_env)
        return self.local_head()

    def edit_tracked(self) -> None:
        (self.work / "README.txt").write_text("edited\n", encoding="utf-8")

    def local_head(self) -> str:
        return _git(self.work, "rev-parse", "HEAD")


def _ticket(repo: _MergeRequestRepo, *, state: str = Ticket.State.CODED, mr: str = PullRequest.State.OPEN) -> Ticket:
    ticket = planned_ticket(state)
    ticket.issue_url = ISSUE_URL
    ticket.save()
    Worktree.objects.create(
        overlay="t3-teatree",
        ticket=ticket,
        repo_path="example-client",
        branch="feat",
        extra={"worktree_path": str(repo.work)},
    )
    if mr:
        PullRequest.objects.create(ticket=ticket, overlay="t3-teatree", url=MR_URL, repo=SLUG, iid=str(MR_ID), state=mr)
    return ticket


def _task(ticket: Ticket, phase: str = "testing", status: str = Task.Status.PENDING) -> Task:
    return Task.objects.create(
        ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id=phase), phase=phase, status=status
    )


def _forge_says(head: str) -> object:
    return patch.object(guard, "live_head_at", return_value=LiveHeadRead.of(head))


def _refusal(ticket: Ticket, head: str, phase: str = "testing") -> str | None:
    with _forge_says(head):
        return guard.open_mr_checkout_refusal(_task(ticket, phase), phase=phase)


def _attest(ticket: Ticket, repo: _MergeRequestRepo) -> str:
    """Record the checkout's present state as the one it was attested at, as a released checkout carries it."""
    digest = checkout_state(repo.work, ticket=ticket).digest
    Worktree.objects.get(ticket=ticket).merge_extra(set_keys={"attested_state": digest})
    return digest


def _finish_testing(ticket: Ticket) -> None:
    task = ticket.tasks.filter(phase="testing", status=Task.Status.PENDING).first() or _task(ticket)
    task.claim(claimed_by="loop")
    TaskAttempt.objects.create(task=task, exit_code=0, result=PASSED_TESTS)
    task.complete()
    ticket.refresh_from_db()


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> _MergeRequestRepo:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    return _MergeRequestRepo(tmp_path)


@pytest.mark.django_db
class TestACleanCheckoutIsMovedToTheOpenMergeRequestHead:
    def test_a_checkout_behind_the_head_is_moved_to_it(self, repo: _MergeRequestRepo) -> None:
        ticket = _ticket(repo)
        old = repo.local_head()
        newer = repo.publish("pushed from elsewhere")

        assert _refusal(ticket, newer) is None

        assert repo.local_head() == newer != old

    def test_a_checkout_ahead_whose_commits_a_remote_holds_is_moved_to_the_head(self, repo: _MergeRequestRepo) -> None:
        ticket = _ticket(repo)
        repo.commit_locally("rescued.txt", pushed_as="factory/rescue/2537")

        assert _refusal(ticket, repo.head) is None

        assert repo.local_head() == repo.head
        assert not (repo.work / "rescued.txt").exists()

    def test_the_e2e_run_opens_on_the_head_too(self, repo: _MergeRequestRepo) -> None:
        ticket = _ticket(repo, state=Ticket.State.TESTED)
        newer = repo.publish("pushed from elsewhere")

        assert _refusal(ticket, newer, phase="e2e") is None

        assert repo.local_head() == newer

    def test_testing_then_records_the_moved_head_and_honours_a_bypass_recorded_there(
        self, repo: _MergeRequestRepo
    ) -> None:
        ticket = _ticket(repo)
        repo.commit_locally("rescued.txt", pushed_as="factory/rescue/2537")
        ticket.merge_extra(set_keys={"dod_e2e_override": {"reason": "decided to skip the e2e run"}})
        E2EBypassApproval.record(ticket=ticket, head_sha=repo.head, approver_id="a.reviewer")
        assert e2e_bypass_recorded(ticket) is False

        assert _refusal(ticket, repo.head) is None
        forge = PublishedE2eRequests()
        forge.publish(FakeMergeRequest(MR_URL, head=repo.head, source_branch="feat", diffs=[{"new_path": VISIBLE}]))
        with forge.serving():
            _finish_testing(ticket)

        assert e2e_bypass_recorded(ticket) is True
        assert ticket.extra[TESTED_HEAD_KEY] == repo.head
        assert sorted(ticket.tasks.filter(status=Task.Status.PENDING).values_list("phase", flat=True)) == ["reviewing"]


@pytest.mark.django_db
class TestABoundE2eRunReadsItsOwnRequest:
    def test_the_head_is_read_on_the_server_the_request_names(self, repo: _MergeRequestRepo) -> None:
        ticket = _ticket(repo, state=Ticket.State.TESTED, mr="")
        request = PullRequest.objects.create(
            ticket=ticket, overlay="t3-teatree", url=SELF_MANAGED_MR_URL, repo=SLUG, iid=str(MR_ID)
        )
        target = E2eTaskTarget(repo.head, request.pk, Worktree.objects.get(ticket=ticket).pk)
        task = _task(ticket, "e2e")
        task.execution_reason = f"Run the changed specs {target.marker}"
        task.save(update_fields=["execution_reason"])
        forge = PublishedE2eRequests()
        forge.publish(FakeMergeRequest(SELF_MANAGED_MR_URL, head=repo.head, source_branch="feat"))

        with declaring([entry("example-client", SLUG)]), on_server(SELF_MANAGED_SERVER), forge.serving() as built:
            assert guard.open_mr_checkout_refusal(task, phase="e2e") is None

        servers = {call.kwargs.get("base_url") for call in cast("MagicMock", built).call_args_list}
        assert servers == {SELF_MANAGED_SERVER}

    def test_an_unbound_run_reads_its_request_head_on_the_server_the_request_names(
        self, repo: _MergeRequestRepo
    ) -> None:
        ticket = _ticket(repo, mr="")
        PullRequest.objects.create(
            ticket=ticket, overlay="t3-teatree", url=SELF_MANAGED_MR_URL, repo=SLUG, iid=str(MR_ID)
        )
        newer = repo.publish("pushed from elsewhere")
        forge = PublishedE2eRequests()
        forge.publish(FakeMergeRequest(SELF_MANAGED_MR_URL, head=newer, source_branch="feat"))

        with declaring([entry("example-client", SLUG)]), on_server(SELF_MANAGED_SERVER), forge.serving() as built:
            assert guard.open_mr_checkout_refusal(_task(ticket), phase="testing") is None

        assert repo.local_head() == newer
        servers = {call.kwargs.get("base_url") for call in cast("MagicMock", built).call_args_list}
        assert servers == {SELF_MANAGED_SERVER}


@pytest.mark.django_db
class TestWorkIsNeverDiscarded:
    def test_a_dirty_checkout_is_left_untouched_and_the_reason_names_it(self, repo: _MergeRequestRepo) -> None:
        ticket = _ticket(repo)
        old = repo.local_head()
        newer = repo.publish("pushed from elsewhere")
        repo.edit_tracked()

        refusal = _refusal(ticket, newer)

        assert refusal is not None
        assert "uncommitted changes" in refusal
        assert old[:12] in refusal
        assert newer[:12] in refusal
        assert repo.local_head() == old
        assert (repo.work / "README.txt").read_text(encoding="utf-8") == "edited\n"

    def test_leftovers_an_ended_run_kept_on_its_rescue_ref_are_set_aside_before_the_move(
        self, repo: _MergeRequestRepo
    ) -> None:
        ticket = _ticket(repo)
        newer = repo.publish("pushed from elsewhere")
        repo.edit_tracked()
        (repo.work / "evidence.txt").write_text("left by the ended run\n", encoding="utf-8")
        interrupted_push.keep(_task(ticket, status=Task.Status.FAILED), attempt=None)

        assert _refusal(ticket, newer) is None

        assert repo.local_head() == newer
        assert not (repo.work / "evidence.txt").exists()
        [rescue] = _git(repo.work, "for-each-ref", "--format=%(refname)", f"{wip_refs()}{ticket.pk}-*").splitlines()
        assert _git(repo.work, "show", f"{rescue}:evidence.txt") == "left by the ended run"
        assert _git(repo.work, "show", f"{rescue}:README.txt") == "edited"

    @pytest.mark.parametrize("added_since", ["more work", "a local setting"])
    def test_a_checkout_holding_anything_the_rescue_ref_does_not_stays_as_it_is(
        self, repo: _MergeRequestRepo, added_since: str
    ) -> None:
        ticket = _ticket(repo)
        newer = repo.publish("pushed from elsewhere")
        repo.edit_tracked()
        interrupted_push.keep(_task(ticket, status=Task.Status.FAILED), attempt=None)
        name = "settings.local.json" if added_since == "a local setting" else "later.txt"
        (repo.work / name).write_text("{}\n", encoding="utf-8")

        refusal = _refusal(ticket, newer)

        assert refusal is not None
        assert "uncommitted changes" in refusal
        assert (repo.work / name).exists()
        assert (repo.work / "README.txt").read_text(encoding="utf-8") == "edited\n"

    def test_a_commit_no_remote_holds_is_left_untouched_and_the_reason_names_it(self, repo: _MergeRequestRepo) -> None:
        ticket = _ticket(repo)
        local = repo.commit_locally("local-only.txt")
        newer = repo.publish("pushed from elsewhere")

        refusal = _refusal(ticket, newer)

        assert refusal is not None
        assert "commits that no remote has" in refusal
        assert repo.local_head() == local
        assert (repo.work / "local-only.txt").exists()


@pytest.mark.django_db
class TestACheckoutAheadOfTheHeadByItsOwnCommitsRunsAsItIs:
    def test_commits_that_descend_from_the_head_and_no_remote_holds_are_left_in_place(
        self, repo: _MergeRequestRepo
    ) -> None:
        ticket = _ticket(repo)
        repo.commit_locally("first.txt")
        ahead = repo.commit_locally("second.txt")

        assert _refusal(ticket, repo.head) is None

        assert repo.local_head() == ahead
        assert (repo.work / "first.txt").exists()
        assert (repo.work / "second.txt").exists()

    def test_the_same_commits_beside_a_head_commit_the_checkout_lacks_are_refused(
        self, repo: _MergeRequestRepo
    ) -> None:
        ticket = _ticket(repo)
        repo.commit_locally("first.txt")
        local = repo.commit_locally("second.txt")
        newer = repo.publish("pushed from elsewhere")

        refusal = _refusal(ticket, newer)

        assert refusal is not None
        assert "commits that no remote has" in refusal
        assert repo.local_head() == local
        assert (repo.work / "second.txt").exists()

    def test_the_same_ahead_state_with_an_uncommitted_change_is_refused(self, repo: _MergeRequestRepo) -> None:
        ticket = _ticket(repo)
        repo.commit_locally("first.txt")
        local = repo.commit_locally("second.txt")
        repo.edit_tracked()

        refusal = _refusal(ticket, repo.head)

        assert refusal is not None
        assert "uncommitted changes" in refusal
        assert repo.local_head() == local
        assert (repo.work / "README.txt").read_text(encoding="utf-8") == "edited\n"

    def test_the_e2e_run_opens_on_the_same_ahead_state_as_it_is(self, repo: _MergeRequestRepo) -> None:
        ticket = _ticket(repo, state=Ticket.State.TESTED)
        repo.commit_locally("first.txt")
        ahead = repo.commit_locally("second.txt")

        assert _refusal(ticket, repo.head, phase="e2e") is None

        assert repo.local_head() == ahead
        assert (repo.work / "second.txt").exists()

    def test_a_review_on_the_same_ahead_state_is_refused_for_the_commits_no_remote_has(
        self, repo: _MergeRequestRepo
    ) -> None:
        ticket = _ticket(repo, state=Ticket.State.TESTED)
        repo.commit_locally("first.txt")
        ahead = repo.commit_locally("second.txt")
        attested = _attest(ticket, repo)

        refusal = _refusal(ticket, repo.head, phase="reviewing")

        assert refusal is not None
        assert "commits that no remote has" in refusal
        assert repo.local_head() == ahead
        assert checkout_state(repo.work, ticket=ticket).digest == attested


@pytest.mark.django_db
class TestNothingChangesWhenThereIsNothingToFollow:
    def test_a_checkout_already_at_the_head_is_left_alone(self, repo: _MergeRequestRepo) -> None:
        ticket = _ticket(repo)
        repo.edit_tracked()

        assert _refusal(ticket, repo.local_head()) is None
        assert (repo.work / "README.txt").read_text(encoding="utf-8") == "edited\n"

    def test_a_ticket_with_no_open_merge_request_is_unchanged(self, repo: _MergeRequestRepo) -> None:
        ticket = _ticket(repo, mr="")
        old = repo.local_head()
        newer = repo.publish("pushed from elsewhere")

        assert _refusal(ticket, newer) is None

        assert repo.local_head() == old

    def test_a_merged_merge_request_is_not_followed(self, repo: _MergeRequestRepo) -> None:
        ticket = _ticket(repo, mr=PullRequest.State.MERGED)
        old = repo.local_head()
        newer = repo.publish("pushed from elsewhere")

        assert _refusal(ticket, newer) is None

        assert repo.local_head() == old

    def test_a_head_the_forge_did_not_name_leaves_the_checkout_as_it_is(self, repo: _MergeRequestRepo) -> None:
        ticket = _ticket(repo)
        old = repo.local_head()
        repo.publish("pushed from elsewhere")
        with patch.object(guard, "live_head_at", return_value=LiveHeadRead(sha="", unreadable=True)):
            assert guard.open_mr_checkout_refusal(_task(ticket), phase="testing") is None

        assert repo.local_head() == old

    def test_a_coding_task_does_not_move_the_checkout(self, repo: _MergeRequestRepo) -> None:
        ticket = _ticket(repo)
        old = repo.local_head()
        newer = repo.publish("pushed from elsewhere")

        assert _refusal(ticket, newer, phase="coding") is None

        assert repo.local_head() == old


@pytest.mark.django_db
class TestAReviewingTaskOnATicketWhoseIssueIsAWorkItemOpensOnTheHead:
    """The own-PR review guard names a pull request from the issue URL, so a work item ticket aligns nothing there."""

    def test_the_issue_url_of_these_tickets_names_no_pull_request(self) -> None:
        assert pr_ref_from_url(ISSUE_URL) is None

    def test_a_checkout_ahead_whose_commit_a_rescue_branch_holds_is_moved_and_its_attestation_carried(
        self, repo: _MergeRequestRepo
    ) -> None:
        ticket = _ticket(repo, state=Ticket.State.TESTED)
        repo.commit_locally("rescued.txt", pushed_as="factory/rescue/2537")
        before = _attest(ticket, repo)

        assert _refusal(ticket, repo.head, phase="reviewing") is None

        assert repo.local_head() == repo.head
        assert not (repo.work / "rescued.txt").exists()
        extra = Worktree.objects.get(ticket=ticket).get_extra()
        after = checkout_state(repo.work, ticket=ticket).digest
        assert after != before
        assert extra["attested_state"] == after
        assert extra["checkout_custody"]["anchor"] == after

    def test_a_bypass_recorded_at_the_head_counts_once_the_review_opens_there(self, repo: _MergeRequestRepo) -> None:
        ticket = _ticket(repo, state=Ticket.State.TESTED)
        repo.commit_locally("rescued.txt", pushed_as="factory/rescue/2537")
        ticket.merge_extra(set_keys={"dod_e2e_override": {"reason": "decided to skip the e2e run"}})
        E2EBypassApproval.record(ticket=ticket, head_sha=repo.head, approver_id="a.reviewer")
        assert e2e_bypass_recorded(ticket) is False

        assert _refusal(ticket, repo.head, phase="reviewing") is None

        assert e2e_bypass_recorded(ticket) is True

    def test_a_dirty_checkout_is_left_untouched_and_the_reason_names_it(self, repo: _MergeRequestRepo) -> None:
        ticket = _ticket(repo, state=Ticket.State.TESTED)
        old = repo.local_head()
        newer = repo.publish("pushed from elsewhere")
        repo.edit_tracked()

        refusal = _refusal(ticket, newer, phase="reviewing")

        assert refusal is not None
        assert "uncommitted changes" in refusal
        assert repo.local_head() == old
        assert (repo.work / "README.txt").read_text(encoding="utf-8") == "edited\n"

    def test_a_commit_no_remote_holds_is_left_untouched_and_the_reason_names_it(self, repo: _MergeRequestRepo) -> None:
        ticket = _ticket(repo, state=Ticket.State.TESTED)
        local = repo.commit_locally("local-only.txt")
        newer = repo.publish("pushed from elsewhere")

        refusal = _refusal(ticket, newer, phase="reviewing")

        assert refusal is not None
        assert "commits that no remote has" in refusal
        assert repo.local_head() == local
        assert (repo.work / "local-only.txt").exists()

    def test_a_reviewer_ticket_is_left_alone(self, repo: _MergeRequestRepo) -> None:
        ticket = _ticket(repo, state=Ticket.State.TESTED)
        Ticket.objects.filter(pk=ticket.pk).update(role=Ticket.Role.REVIEWER)
        ticket.refresh_from_db()
        old = repo.local_head()
        newer = repo.publish("pushed from elsewhere")

        assert _refusal(ticket, newer, phase="reviewing") is None

        assert repo.local_head() == old


class _HarnessOpenedError(AssertionError):
    pass


@pytest.mark.usefixtures("cold_config_store")
@pytest.mark.django_db(transaction=True)
class TestTheGuardRunsBeforeADispatchOpens:
    @staticmethod
    def _dispatch(task: Task, head: str, phase: str = "testing") -> list[object]:
        spawned: list[object] = []

        def _open(*, options: object = None, **_: object) -> object:
            spawned.append(options)
            raise _HarnessOpenedError

        with TemporaryDirectory() as directory:
            for name in (
                "bdd-test-creation",
                "test",
                "e2e",
                "interactive",
                "internals",
                "rules",
                "platforms",
                "code",
                "ac-python",
                "ac-django",
            ):
                skill = Path(directory) / name / "SKILL.md"
                skill.parent.mkdir()
                skill.write_text(f"# {name}\n", encoding="utf-8")
            with (
                _forge_says(head),
                patch.object(runner_mod.shutil, "which", return_value="/usr/bin/claude"),
                patch.object(harness_mod, "ClaudeSDKClient", _open),
                patch.object(skill_injection_mod, "harness_skills_dirs", return_value=[Path(directory)]),
                patch.object(skill_assurance_mod, "harness_skills_dirs", return_value=[Path(directory)]),
                patch.object(skill_index, "install_roots", return_value=[Path(directory)]),
                suppress(_HarnessOpenedError),
            ):
                run_agent(task, phase=phase, overlay_skill_metadata={})
        return spawned

    def test_the_task_opens_on_the_moved_checkout(self, repo: _MergeRequestRepo) -> None:
        ticket = _ticket(repo)
        newer = repo.publish("pushed from elsewhere")

        spawned = self._dispatch(_task(ticket), newer)

        assert repo.local_head() == newer
        assert spawned, "a clean checkout moved to the head must open the harness"

    def test_a_reviewing_task_on_a_work_item_ticket_opens_on_the_moved_checkout(self, repo: _MergeRequestRepo) -> None:
        ticket = _ticket(repo, state=Ticket.State.TESTED)
        repo.commit_locally("rescued.txt", pushed_as="factory/rescue/2537")

        self._dispatch(_task(ticket, "reviewing"), repo.head, phase="reviewing")

        assert repo.local_head() == repo.head

    def test_a_checkout_ahead_by_its_own_commits_opens_the_harness_as_it_is(self, repo: _MergeRequestRepo) -> None:
        ticket = _ticket(repo)
        repo.commit_locally("first.txt")
        ahead = repo.commit_locally("second.txt")
        task = _task(ticket)

        spawned = self._dispatch(task, repo.head)

        task.refresh_from_db()
        assert spawned, "a clean checkout ahead of the head by its own commits must open the harness"
        assert task.status != Task.Status.FAILED
        assert repo.local_head() == ahead

    def test_a_dirty_checkout_fails_the_task_with_the_reason_and_never_opens_the_harness(
        self, repo: _MergeRequestRepo
    ) -> None:
        ticket = _ticket(repo)
        old = repo.local_head()
        newer = repo.publish("pushed from elsewhere")
        repo.edit_tracked()
        task = _task(ticket)

        spawned = self._dispatch(task, newer)

        task.refresh_from_db()
        assert spawned == []
        assert task.status == Task.Status.FAILED
        assert "uncommitted changes" in task.attempts.order_by("-pk").first().error
        assert repo.local_head() == old

    def test_commits_no_remote_has_beside_a_stale_head_queue_the_push_and_park_the_task(
        self, repo: _MergeRequestRepo
    ) -> None:
        ticket = _ticket(repo)
        local = repo.commit_locally("local-only.txt")
        newer = repo.publish("pushed from elsewhere")
        task = _task(ticket)

        with patch.object(
            interrupted_push, "keep", return_value=f"{interrupted_push.QUEUED} feat (job abcd1234)"
        ) as queued:
            spawned = self._dispatch(task, newer)

        task.refresh_from_db()
        assert spawned == []
        queued.assert_called()
        assert task.status != Task.Status.FAILED
        assert "commits that no remote has" in task.attempts.order_by("-pk").first().error
        assert repo.local_head() == local
