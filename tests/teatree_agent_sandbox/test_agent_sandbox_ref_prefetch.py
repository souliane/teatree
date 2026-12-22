"""The refs a task names reach the ticket's checkout through the worker before the run starts, because a slot has no forge."""

import subprocess
from collections.abc import Iterator
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from unittest.mock import create_autospec, patch

import httpx
import pytest
from django.core.management import call_command
from django.core.management.base import CommandError

from teatree.agent_sandbox.dispatch_settlement import PARK_DEFERRALS
from teatree.agent_sandbox.ref_prefetch import MISSING_MARKER, UNREADABLE_MARKER, NamedRefs
from teatree.agents.runner import run_agent
from teatree.core.backend_protocols import CodeHostBackend
from teatree.core.models import LIMIT_PARKED_PREFIX, DeferredQuestion, Task, Worktree
from teatree.utils.env import RUN_TASK_ENV
from teatree.utils.git_run import git_env_without_overrides
from tests._agent_sandbox_worker_kit import Worker, install_stack_skills, planned_task, running_worker

TAG = "release-mark-0123abcde"


def _git(*args: str, cwd: Path) -> str:
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args]
    return subprocess.run(
        git, cwd=cwd, check=True, capture_output=True, text=True, env=git_env_without_overrides()
    ).stdout


@dataclass(frozen=True, slots=True)
class Forge:
    bare: Path
    checkout: Path

    def tags_in_checkout(self) -> list[str]:
        return _git("tag", "-l", cwd=self.checkout).split()

    def tag_on_forge(self, name: str, tmp_path: Path) -> None:
        pusher = tmp_path / f"pusher-{name}"
        _git("clone", "-q", str(self.bare), str(pusher), cwd=tmp_path)
        _git("tag", name, cwd=pusher)
        _git("push", "-q", "origin", f"refs/tags/{name}", cwd=pusher)


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch) -> Iterator[Worker]:
    with running_worker(monkeypatch) as worker:
        yield worker


@pytest.fixture
def stack_skills_installed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    install_stack_skills(tmp_path, monkeypatch)


def _state_of(work_tree: Path) -> str:
    refs = _git("for-each-ref", "--format=%(refname) %(objectname)", cwd=work_tree)
    return refs + _git("status", "--porcelain", cwd=work_tree)


@dataclass(frozen=True, slots=True)
class HookRepository:
    work_tree: Path
    recorded: str

    def is_untouched(self) -> bool:
        return _state_of(self.work_tree) == self.recorded


@pytest.fixture
def hook_repository(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> HookRepository:
    work_tree = tmp_path / "hook-repository"
    _git("init", "-q", "-b", "main", str(work_tree), cwd=tmp_path)
    (work_tree / "README").write_text("outer", encoding="utf-8")
    _git("add", "README", cwd=work_tree)
    _git("commit", "-q", "-m", "outer", cwd=work_tree)
    monkeypatch.setenv("GIT_DIR", str(work_tree / ".git"))
    monkeypatch.setenv("GIT_WORK_TREE", str(work_tree))
    monkeypatch.setenv("GIT_INDEX_FILE", str(work_tree / ".git" / "index"))
    return HookRepository(work_tree, _state_of(work_tree))


@pytest.fixture
def forge(tmp_path: Path) -> Forge:
    bare = tmp_path / "forge.git"
    seed = tmp_path / "seed"
    _git("init", "-q", "--bare", "-b", "main", str(bare), cwd=tmp_path)
    _git("clone", "-q", str(bare), str(seed), cwd=tmp_path)
    (seed / "README").write_text("seed", encoding="utf-8")
    _git("add", "README", cwd=seed)
    _git("commit", "-q", "-m", "seed", cwd=seed)
    _git("push", "-q", "origin", "HEAD:main", cwd=seed)
    clone = tmp_path / "clone"
    _git("clone", "-q", str(bare), str(clone), cwd=tmp_path)
    checkout = tmp_path / "checkout"
    _git("worktree", "add", "-q", "-b", "671", str(checkout), "origin/main", cwd=clone)
    return Forge(bare, checkout)


def _task_naming(forge: Forge, reason: str) -> Task:
    task = planned_task()
    task.execution_reason = reason
    task.save(update_fields=["execution_reason"])
    Worktree.objects.create(
        ticket=task.ticket,
        overlay="t3-teatree",
        repo_path="example-factory",
        branch="671",
        extra={"worktree_path": str(forge.checkout)},
    )
    return task


@pytest.mark.django_db
@pytest.mark.usefixtures("stack_skills_installed")
class TestTheRefsATaskNames:
    def test_a_tag_only_the_forge_holds_is_in_the_checkout_before_the_child_starts(
        self, worker: Worker, forge: Forge, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        forge.tag_on_forge(TAG, tmp_path)
        task = _task_naming(forge, f"Check the marker `{TAG}` first")
        monkeypatch.setenv("FAKE_LAUNCHER_TAGS_IN", str(forge.checkout))
        assert TAG not in forge.tags_in_checkout()

        run_agent(task, phase="coding", overlay_skill_metadata={})

        assert len(worker.launches) == 1
        assert TAG in worker.tags_seen_by_the_child
        assert TAG in forge.tags_in_checkout()

    def test_a_word_that_is_not_a_ref_on_the_forge_is_ignored(self, worker: Worker, forge: Forge) -> None:
        task = _task_naming(forge, "Read `src/x.py` and the `not-a-ref` note")

        run_agent(task, phase="coding", overlay_skill_metadata={})

        assert len(worker.launches) == 1

    def test_a_forge_that_cannot_be_asked_holds_back_no_dispatch_that_names_no_explicit_ref(
        self, worker: Worker, forge: Forge, tmp_path: Path
    ) -> None:
        task = _task_naming(forge, f"Check the marker `{TAG}`")
        _git("remote", "set-url", "origin", str(tmp_path / "gone.git"), cwd=forge.checkout)

        run_agent(task, phase="coding", overlay_skill_metadata={})

        assert len(worker.launches) == 1

    @pytest.mark.usefixtures("factory_scene")
    def test_the_hook_config_is_read_from_the_forge_for_the_project_the_ticket_records(
        self, worker: Worker, forge: Forge
    ) -> None:
        task = _task_naming(forge, "Read `src/x.py`")
        answer = httpx.Response(200, text="repos: []\n", request=httpx.Request("GET", "https://gitlab.example"))

        with (
            patch("teatree.agent_sandbox.bot_forge_read.factory_bot_token", return_value="factory"),
            patch("teatree.forge_client.pool.api.get", return_value=answer) as asked,
        ):
            run_agent(task, phase="coding", overlay_skill_metadata={})

        assert [call.args[0].partition("/projects/")[2] for call in asked.call_args_list] == [
            "example-group%2Ftooling%2Fexample-factory/repository/files/prek.toml/raw?ref=HEAD"
        ]
        assert len(worker.launches) == 1


@pytest.mark.django_db
@pytest.mark.usefixtures("stack_skills_installed")
class TestTheGitVariablesAHookExports:
    def test_a_forge_built_and_read_under_them_leaves_the_hooks_repository_untouched(
        self,
        hook_repository: HookRepository,
        worker: Worker,
        forge: Forge,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        forge.tag_on_forge(TAG, tmp_path)
        task = _task_naming(forge, f"Check the marker `{TAG}` first")
        monkeypatch.setenv("FAKE_LAUNCHER_TAGS_IN", str(forge.checkout))

        run_agent(task, phase="coding", overlay_skill_metadata={})

        assert TAG in worker.tags_seen_by_the_child
        assert TAG in forge.tags_in_checkout()
        assert hook_repository.is_untouched()


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("stack_skills_installed")
class TestARefTheForgeLacks:
    def test_an_explicit_ref_in_the_task_defers_the_dispatch_then_lets_it_start_and_asks_nobody(
        self, worker: Worker, forge: Forge
    ) -> None:
        task = _task_naming(forge, "Build on refs/tags/never-pushed")

        parked = [run_agent(task, phase="coding", overlay_skill_metadata={}) for _ in range(PARK_DEFERRALS)]
        assert not worker.launches
        run_agent(task, phase="coding", overlay_skill_metadata={})

        assert all(
            attempt.error.startswith(LIMIT_PARKED_PREFIX) and MISSING_MARKER in attempt.error for attempt in parked
        )
        assert "refs/tags/never-pushed" in parked[0].error
        assert len(worker.launches) == 1
        assert not DeferredQuestion.objects.exists()

    @pytest.mark.parametrize("text", ["Reset to origin/HEAD first", "Reset to refs/heads/HEAD first"])
    def test_a_symbolic_ref_in_the_task_defers_nothing(self, worker: Worker, forge: Forge, text: str) -> None:
        task = _task_naming(forge, text)

        run_agent(task, phase="coding", overlay_skill_metadata={})

        assert len(worker.launches) == 1

    @pytest.mark.parametrize("text", ["Rebase on origin/548 first", "Review git log origin/main..HEAD"])
    def test_a_remote_tracking_name_defers_nothing(self, worker: Worker, forge: Forge, text: str) -> None:
        task = _task_naming(forge, text)

        run_agent(task, phase="coding", overlay_skill_metadata={})

        assert len(worker.launches) == 1

    def test_a_remote_tracking_name_the_forge_holds_is_fetched(self, worker: Worker, forge: Forge) -> None:
        _git("push", "-q", "origin", "HEAD:refs/heads/548", cwd=forge.checkout)
        task = _task_naming(forge, "Rebase on origin/548 first")

        run_agent(task, phase="coding", overlay_skill_metadata={})

        remotes = _git("for-each-ref", "--format=%(refname)", "refs/remotes/origin", cwd=forge.checkout).split()
        assert "refs/remotes/origin/548" in remotes
        assert len(worker.launches) == 1

    def test_a_branch_only_the_issue_cites_holds_back_no_dispatch(self, worker: Worker, forge: Forge) -> None:
        task = _task_naming(forge, "Fix the finding")
        task.ticket.extra = {"issue_title": "Rebuild origin/factory/601-gone"}
        task.ticket.save(update_fields=["extra"])
        host = create_autospec(CodeHostBackend, instance=True)
        host.get_issue.return_value = {"description": "Was deleted: origin/factory/600-old, reset to origin/HEAD."}

        with patch("teatree.agent_sandbox.ref_prefetch.get_backend_provider") as provider:
            provider.return_value.get_code_host_for_url.return_value = host
            run_agent(task, phase="coding", overlay_skill_metadata={})

        assert host.get_issue.called
        assert len(worker.launches) == 1

    def test_a_branch_only_the_issue_cites_is_still_fetched_when_the_forge_has_it(
        self, worker: Worker, forge: Forge
    ) -> None:
        _git("push", "-q", "origin", "HEAD:refs/heads/factory/602-live", cwd=forge.checkout)
        task = _task_naming(forge, "Fix the finding")
        host = create_autospec(CodeHostBackend, instance=True)
        host.get_issue.return_value = {"description": "Continue from origin/factory/602-live"}

        with patch("teatree.agent_sandbox.ref_prefetch.get_backend_provider") as provider:
            provider.return_value.get_code_host_for_url.return_value = host
            run_agent(task, phase="coding", overlay_skill_metadata={})

        remotes = _git("for-each-ref", "--format=%(refname)", "refs/remotes/origin", cwd=forge.checkout).split()
        assert "refs/remotes/origin/factory/602-live" in remotes
        assert len(worker.launches) == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("stack_skills_installed")
class TestAForgeThatCannotBeAsked:
    def test_a_forge_that_cannot_be_asked_defers_a_dispatch_that_names_an_explicit_ref_and_then_lets_it_start(
        self, worker: Worker, forge: Forge, tmp_path: Path
    ) -> None:
        task = _task_naming(forge, f"Build on refs/tags/{TAG}")
        _git("remote", "set-url", "origin", str(tmp_path / "gone.git"), cwd=forge.checkout)

        parked = [run_agent(task, phase="coding", overlay_skill_metadata={}) for _ in range(PARK_DEFERRALS)]
        assert not worker.launches
        run_agent(task, phase="coding", overlay_skill_metadata={})

        assert all(UNREADABLE_MARKER in attempt.error for attempt in parked)
        assert len(worker.launches) == 1

    def test_a_forge_that_cannot_be_asked_holds_back_no_dispatch_that_names_only_a_remote_tracking_name(
        self, worker: Worker, forge: Forge, tmp_path: Path
    ) -> None:
        task = _task_naming(forge, "Rebase on origin/548 first")
        _git("remote", "set-url", "origin", str(tmp_path / "gone.git"), cwd=forge.checkout)

        run_agent(task, phase="coding", overlay_skill_metadata={})

        assert len(worker.launches) == 1


class TestTheNamesInTheText:
    @pytest.mark.parametrize(
        ("text", "explicit"),
        [
            (
                "refs/heads/factory/12-fix-cart-emptying-after-the-",
                "refs/heads/factory/12-fix-cart-emptying-after-the-",
            ),
            (
                "origin/34-tidy-imports-the-parser-reads-files-",
                "refs/heads/34-tidy-imports-the-parser-reads-files-",
            ),
            ("refs/heads/origin/feature", "refs/heads/origin/feature"),
            ("origin/feature", "refs/heads/feature"),
            ("Continue from origin/feature.", "refs/heads/feature"),
            ("Continue from origin/feature-.", "refs/heads/feature-"),
        ],
    )
    def test_branch_spelling_is_preserved_when_sentence_punctuation_is_removed(self, text: str, explicit: str) -> None:
        named = NamedRefs.from_text(text)

        assert named.explicit == {explicit}
        assert any(word.endswith(explicit.removeprefix("refs/heads/")) for word in named.words)

    @pytest.mark.parametrize(
        ("text", "explicit"),
        [
            ("refs/tags/v1.2", {"refs/tags/v1.2"}),
            ("see origin/feature/x.", {"refs/heads/feature/x"}),
            ("on refs/heads/main, then stop", {"refs/heads/main"}),
            ("the `release-mark-0123abcde` marker", set()),
            ("reset to origin/HEAD, then refs/heads/HEAD", set()),
            ("is not refs/heads/factory/<name>; kept as refs/heads/factory/rescue/<name>", set()),
            ("diff origin/main...HEAD", {"refs/heads/main"}),
            ("log refs/heads/main..0a1b2c3", {"refs/heads/main"}),
        ],
    )
    def test_only_a_ref_spelled_out_in_full_is_explicit(self, text: str, explicit: set[str]) -> None:
        assert NamedRefs.from_text(text).explicit == explicit

    def test_every_word_is_a_candidate_with_the_punctuation_around_it_dropped(self) -> None:
        named = NamedRefs.from_text("Check `release-mark-0123abcde`, then v1.2. and feature/x.")

        assert {"release-mark-0123abcde", "v1.2", "feature/x"} <= named.words


@pytest.mark.django_db
class TestARunsOwnFetchThroughTheWorker:
    def test_a_branch_pushed_after_the_run_started_reaches_the_checkout(
        self, forge: Forge, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv(RUN_TASK_ENV, raising=False)
        task = _task_naming(forge, "plain work")
        pusher = tmp_path / "pusher-branch"
        _git("clone", "-q", str(forge.bare), str(pusher), cwd=tmp_path)
        _git("push", "-q", "origin", "HEAD:refs/heads/late-branch", cwd=pusher)

        call_command("started_tickets", "fetch-refs", str(task.ticket.pk), "late-branch", stdout=StringIO())

        assert "refs/remotes/origin/late-branch" in _git("for-each-ref", cwd=forge.checkout)

    def test_a_branch_the_forge_lacks_fails_naming_it(self, forge: Forge, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv(RUN_TASK_ENV, raising=False)
        task = _task_naming(forge, "plain work")

        with pytest.raises(CommandError, match="refs/heads/never-pushed"):
            call_command("started_tickets", "fetch-refs", str(task.ticket.pk), "never-pushed")
