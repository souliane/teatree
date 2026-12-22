"""A run whose phase commits starts only once the worker holds what its slot's prek needs; else one card names why."""

import subprocess
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.parse import quote

import httpx
import pytest

from teatree.agent_sandbox.dispatch_settlement import PARK_DEFERRALS
from teatree.agents.runner import run_agent
from teatree.core.modelkit.task_failure_taxonomy import FailureKind, classify_failure
from teatree.core.models import DeferredQuestion, Task, TaskAttempt, Worktree
from teatree.core.models.blocked_step import parked_question
from teatree.ops.models import ForgeWrite
from teatree.utils.git_run import git_env_without_overrides
from tests._agent_sandbox_worker_kit import Worker, install_stack_skills, planned_task, running_worker

FORGE = "https://gitlab.com"
PROJECT = "example-group/tooling/example-factory"
PRESENT = "example-group/hook-repo"
ABSENT = "example-group/absent-hooks"


def _git(*args: str, cwd: Path) -> str:
    git = ["git", "-c", "user.name=t", "-c", "user.email=t@example.test", *args]
    return subprocess.run(
        git, cwd=cwd, check=True, capture_output=True, text=True, env=git_env_without_overrides()
    ).stdout.strip()


def _config(project: str, rev: str) -> str:
    return f"repos:\n  - repo: {FORGE}/{project}\n    rev: {rev}\n    hooks:\n      - id: noop\n"


class Forge:
    def __init__(self, root: Path) -> None:
        self.root = root
        hooks = root / "forge" / f"{PRESENT}.git"
        hooks.mkdir(parents=True)
        _git("init", "-q", "-b", "main", ".", cwd=hooks)
        (hooks / ".pre-commit-hooks.yaml").write_text("- id: noop\n  name: noop\n  entry: 'true'\n  language: system\n")
        _git("add", ".", cwd=hooks)
        _git("commit", "-q", "-m", "hooks", cwd=hooks)
        self.rev = _git("rev-parse", "HEAD", cwd=hooks)
        self.config = "repos: []\n"
        self.posted = Mock(return_value=True)

    def api(self, url: str, **_: object) -> httpx.Response:
        request = httpx.Request("GET", url)
        if url.endswith(f"projects/{quote(PROJECT, safe='')}/repository/files/.pre-commit-config.yaml/raw?ref=HEAD"):
            return httpx.Response(200, text=self.config, request=request)
        return httpx.Response(404, json={}, request=request)

    def task(self, phase: str = "coding") -> Task:
        task = planned_task(535 + Task.objects.count())
        Task.objects.filter(pk=task.pk).update(phase=phase)
        checkout = self.root / f"checkout-{task.pk}"
        _git("init", "-q", "-b", "main", str(checkout), cwd=self.root)
        Worktree.objects.create(
            ticket=task.ticket, overlay="t3-teatree", repo_path="example-factory", branch="main",
            extra={"worktree_path": str(checkout)},
        )  # fmt: skip
        return Task.objects.get(pk=task.pk)


@pytest.fixture
def forge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, factory_scene: object, owned_example_group: None
) -> Iterator[Forge]:
    install_stack_skills(tmp_path, monkeypatch)
    (tmp_path / "home" / ".gitconfig").write_text(
        f'[url "file://{tmp_path / "forge"}/"]\n\tinsteadOf = {FORGE}/\n', encoding="utf-8"
    )
    box = Forge(tmp_path)
    with (
        patch("teatree.agent_sandbox.bot_forge_read.factory_bot_token", return_value="factory"),
        patch("teatree.forge_client.pool.api.get", side_effect=box.api),
        patch("teatree.forge_writes.log_line.post_text", new=box.posted),
    ):
        yield box


@pytest.fixture
def worker(monkeypatch: pytest.MonkeyPatch) -> Iterator[Worker]:
    with running_worker(monkeypatch) as worker:
        yield worker


def _requests() -> list[ForgeWrite]:
    return list(ForgeWrite.objects.filter(method="REQUEST", kind="capability_missing"))


def _cards() -> list[DeferredQuestion]:
    return list(DeferredQuestion.owner_pending())


@pytest.mark.django_db(transaction=True)
@pytest.mark.usefixtures("threads_share_the_test_database")
class TestAHookRepositoryTheWorkerCannotMirror:
    def test_a_committing_run_never_starts_and_fails_as_capability_missing_naming_the_repository(
        self, worker: Worker, forge: Forge
    ) -> None:
        forge.config = _config(ABSENT, forge.rev)
        task = forge.task()

        attempt = run_agent(task, phase="coding", overlay_skill_metadata={})

        assert worker.launches == []
        assert isinstance(attempt, TaskAttempt)
        assert classify_failure(attempt.error) == FailureKind.CAPABILITY_MISSING
        assert ABSENT in attempt.error
        assert Task.objects.get(pk=task.pk).status == Task.Status.FAILED
        [card] = _cards()
        assert card.parked_task_id == task.pk
        assert parked_question(task.ticket) == card
        assert f"{FORGE}/{ABSENT}" in str(card.evidence)
        assert _requests() == []
        assert forge.posted.call_count == 0

    @pytest.mark.usefixtures("worker")
    def test_a_run_that_still_cannot_fetch_after_the_answer_asks_again(self, forge: Forge) -> None:
        forge.config = _config(ABSENT, forge.rev)
        task = forge.task()
        run_agent(task, phase="coding", overlay_skill_metadata={})
        [first] = _cards()
        assert first.apply_answer("Access given", resolved_via=DeferredQuestion.ResolvedVia.SLACK) is not None
        resumed = Task.objects.create(ticket=task.ticket, session=task.session, phase="coding", parent_task=task)

        run_agent(resumed, phase="coding", overlay_skill_metadata={})

        assert DeferredQuestion.objects.filter(parked_task=resumed).exists()

    @pytest.mark.usefixtures("worker")
    def test_each_ticket_it_stops_is_parked_on_one_card_of_its_own(self, forge: Forge) -> None:
        forge.config = _config(ABSENT, forge.rev)
        first, second = forge.task(), forge.task()

        run_agent(first, phase="coding", overlay_skill_metadata={})
        run_agent(second, phase="coding", overlay_skill_metadata={})

        assert sorted(card.parked_task_id for card in _cards()) == [first.pk, second.pk]
        assert forge.posted.call_count == 0

    def test_a_reviewing_run_that_commits_nothing_still_starts(self, worker: Worker, forge: Forge) -> None:
        forge.config = _config(ABSENT, forge.rev)
        review_skill = forge.root / "home" / ".claude" / "skills" / "code-review"
        review_skill.mkdir(parents=True)
        (review_skill / "SKILL.md").write_text("---\nname: code-review\n---\n\ncode-review\n", encoding="utf-8")

        run_agent(forge.task("reviewing"), phase="reviewing", overlay_skill_metadata={})

        assert len(worker.launches) == 1
        assert _cards() == []

    def test_a_fetch_that_may_succeed_later_parks_then_fails_once_retries_are_spent(
        self, worker: Worker, forge: Forge
    ) -> None:
        forge.config = _config(PRESENT, forge.rev)
        task = forge.task()
        flaky = subprocess.CompletedProcess([], 128, "", "fatal: unable to access: Could not resolve host")

        with patch("teatree.agent_sandbox.hook_mirrors.run_with_status", return_value=flaky):
            outcomes = [run_agent(task, phase="coding", overlay_skill_metadata={}) for _ in range(PARK_DEFERRALS + 1)]

        kinds = [classify_failure(outcome.error) for outcome in outcomes if isinstance(outcome, TaskAttempt)]
        assert kinds == [FailureKind.USAGE_LIMIT_PARKED] * PARK_DEFERRALS + [FailureKind.CAPABILITY_MISSING]
        assert worker.launches == []
        assert [card.parked_task_id for card in _cards()] == [task.pk]


@pytest.mark.django_db
class TestAHookRepositoryTheWorkerMirrors:
    def test_the_run_starts(self, worker: Worker, forge: Forge) -> None:
        forge.config = _config(PRESENT, forge.rev)

        run_agent(forge.task(), phase="coding", overlay_skill_metadata={})

        assert len(worker.launches) == 1
        assert _cards() == []
