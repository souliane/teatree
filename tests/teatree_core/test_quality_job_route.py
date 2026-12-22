"""Where run pods exist, a quality tool asked for in a role runs as a typed job in one, bound to the checkout's commit.

The role itself never starts it: each tool's command hands the commit to the sandbox seam and exits with its answer.
"""

import os
from collections.abc import Iterator
from dataclasses import dataclass, field
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.core.management.base import CommandError
from typer.testing import CliRunner

from teatree.cli import app
from teatree.core.models import Ticket, Worktree
from teatree.core.quality_job_route import NO_BASE, REFUSED_STATUS, WRONG_TREE_STATUS, QualityJobRoute, RoutedRun
from teatree.deploy_roles import ROLE_SETTING, Role
from teatree.types import DbImportStrategy
from teatree.utils import run_database
from teatree.utils.git_containment.checkout_content import QualityTool
from tests._control_plane import enter_control_plane
from tests._git_repo import make_git_repo, run_git

BASE = "main"


@dataclass
class RunPods:
    """The sandbox seam as run pods answer it: the requests it got, and the status every job comes to."""

    status: int = 0
    asked: list[tuple[str, Path, str, str]] = field(default_factory=list)

    def quality_job(self, tool: str, repo: Path, *, head: str, base: str) -> tuple[int, str]:
        self.asked.append((tool, repo.resolve(), head, base))
        return self.status, f"the {tool} job came to {self.status}"


@dataclass(frozen=True, slots=True)
class Scene:
    repo: Path
    head: str
    pods: RunPods

    def invoke(self, tool: QualityTool, *extra: str) -> tuple[int, str]:
        """Run *tool*'s own command from the checkout, as an operator would in the role: its status and output."""
        if tool is QualityTool.MUTANT_TABLE:
            out = StringIO()
            with patch("teatree.ops.management.commands.mutant_table.is_factory_repo", return_value=True):
                try:
                    call_command("mutant_table", "measure", "--expect-sha", self.head, *extra, stdout=out)
                except CommandError as exc:
                    return 1, str(exc)
            return 0, out.getvalue()
        words = {
            QualityTool.VERIFY_GATES: ["tool", "verify-gates", "--expect-sha", self.head, "--repo", str(self.repo)],
            QualityTool.PUSH_GATE: ["tool", "push-gate", "--run", "--base", BASE],
            QualityTool.REVIEW_EVIDENCE: ["tool", "review-evidence", "--expect-sha", self.head, "--base", BASE],
            QualityTool.REVERT_SWEEP: ["tool", "revert-sweep", "--expect-sha", self.head, "--base", BASE],
            QualityTool.MUTATION_RUN: ["mutation", "run", "--target", BASE],
        }[tool]
        result = CliRunner().invoke(app, [*words, *extra])
        assert result.exception is None or isinstance(result.exception, SystemExit), result.output
        return result.exit_code, result.output


_BASES = {
    QualityTool.VERIFY_GATES: NO_BASE,
    QualityTool.PUSH_GATE: BASE,
    QualityTool.REVIEW_EVIDENCE: BASE,
    QualityTool.REVERT_SWEEP: BASE,
    QualityTool.MUTATION_RUN: BASE,
    QualityTool.MUTANT_TABLE: NO_BASE,
}


@pytest.fixture
def scene(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Scene]:
    for name, value in {
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_TERMINAL_PROMPT": "0",
    }.items():
        monkeypatch.setenv(name, value)
    enter_control_plane(monkeypatch)
    repo = make_git_repo(tmp_path / "checkout").resolve()
    monkeypatch.chdir(repo)
    pods = RunPods()
    with patch("teatree.core.overlays.sandbox.sandbox", return_value=pods):
        yield Scene(repo, run_git(repo, "rev-parse", "HEAD"), pods)


@dataclass(frozen=True, slots=True)
class Declares:
    """An invented project's overlay: the database and the services it declares, nothing else."""

    database: DbImportStrategy | None = None
    services: tuple[str, ...] = ()

    def db_import_strategy(self, _worktree: Worktree) -> DbImportStrategy | None:
        return self.database

    def services_config(self, _worktree: Worktree) -> dict[str, object]:
        return {name: {} for name in self.services}

    def compose_file(self, _worktree: Worktree) -> str:
        return ""

    def docker_services(self, _worktree: Worktree) -> set[str]:
        return set()


@pytest.mark.django_db
class TestAToolAskedForInARoleRunsInARunPod:
    @pytest.mark.parametrize("tool", list(QualityTool))
    def test_the_role_hands_the_tool_and_its_commit_to_a_run_pod_and_starts_nothing_itself(
        self, scene: Scene, tool: QualityTool
    ) -> None:
        status, output = scene.invoke(tool)

        assert (status, output.strip().splitlines()[-1]) == (0, f"the {tool} job came to 0")
        assert scene.pods.asked == [(tool.value, scene.repo, scene.head, _BASES[tool])]

    @pytest.mark.parametrize("tool", list(QualityTool))
    def test_a_job_that_did_not_pass_fails_the_command(self, scene: Scene, tool: QualityTool) -> None:
        scene.pods.status = 1

        status, output = scene.invoke(tool)

        assert (status, output.strip().splitlines()[-1]) == (1, f"the {tool} job came to 1")

    @pytest.mark.parametrize(
        ("tool", "extra"),
        [
            (QualityTool.VERIFY_GATES, "--allow-main-clone"),
            (QualityTool.REVERT_SWEEP, "--test-command=pytest -x"),
            (QualityTool.MUTATION_RUN, "--all"),
            (QualityTool.MUTATION_RUN, "--update-baseline"),
        ],
    )
    def test_an_option_a_job_does_not_carry_starts_no_job(self, scene: Scene, tool: QualityTool, extra: str) -> None:
        status, output = scene.invoke(tool, extra)

        assert status == WRONG_TREE_STATUS
        assert "takes no" in output
        assert scene.pods.asked == []

    def test_a_checkout_at_another_commit_than_the_one_named_starts_no_job(self, scene: Scene) -> None:
        run_git(scene.repo, "commit", "-q", "--allow-empty", "-m", "later")

        status, output = scene.invoke(QualityTool.REVIEW_EVIDENCE)

        assert status == WRONG_TREE_STATUS
        assert "nothing was judged" in output
        assert scene.pods.asked == []

    @staticmethod
    def _route_project(scene: Scene, declares: Declares) -> RoutedRun | None:
        Worktree.objects.create(
            ticket=Ticket.objects.create(),
            overlay="teatree",
            repo_path="example/project",
            branch="feature",
            extra={"worktree_path": str(scene.repo)},
        )
        with patch("teatree.core.overlay_loader.get_overlay_for_worktree", return_value=declares):
            return QualityJobRoute.run(QualityTool.PUSH_GATE, scene.repo, base=BASE)

    @pytest.mark.parametrize(
        ("declares", "named"),
        [
            pytest.param(Declares({"kind": "dump"}), "need a database import its", id="database"),
            pytest.param(Declares({"kind": "dump"}, ("cache",)), "a database import and services", id="both"),
            pytest.param(Declares(None, ("cache",)), "need services its", id="services"),
        ],
    )
    def test_a_project_that_declares_a_database_or_services_is_refused_before_any_job(
        self, scene: Scene, monkeypatch: pytest.MonkeyPatch, declares: Declares, named: str
    ) -> None:
        monkeypatch.setenv(run_database.SETTING, "17")

        routed = self._route_project(scene, declares)

        assert routed is not None
        assert routed.status == REFUSED_STATUS
        assert named in routed.report
        assert scene.pods.asked == []

    def test_a_registered_project_that_declares_nothing_runs_in_a_run_pod(self, scene: Scene) -> None:
        Worktree.objects.create(
            ticket=Ticket.objects.create(),
            overlay="t3-teatree",
            repo_path="example/project",
            branch="feature",
            extra={"worktree_path": str(scene.repo)},
        )

        assert QualityJobRoute.run(QualityTool.PUSH_GATE, scene.repo, base=BASE) == RoutedRun(
            0, "the push-gate job came to 0"
        )

    def test_a_role_with_no_sandbox_seam_refuses(self, scene: Scene) -> None:
        with patch("teatree.core.overlays.sandbox.sandbox", return_value=None):
            routed = QualityJobRoute.run(QualityTool.VERIFY_GATES, scene.repo)

        assert routed is not None
        assert routed.status == REFUSED_STATUS


@pytest.mark.parametrize("role", ["", Role.AGENT_RUN], ids=["a-clone", "a-run-pod"])
def test_outside_the_control_plane_the_tool_runs_where_it_was_asked_for(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, role: str
) -> None:
    monkeypatch.setenv(ROLE_SETTING, role)

    with patch("teatree.core.overlays.sandbox.sandbox") as seam:
        assert QualityJobRoute.run(QualityTool.VERIFY_GATES, tmp_path) is None

    seam.assert_not_called()
