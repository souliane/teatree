"""Step 3a of the architectural-review skill: the pass owns a per-pass ticket before it pushes."""

import ast
import json
import shutil
import subprocess
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from io import StringIO
from pathlib import Path
from typing import cast
from unittest.mock import patch
from urllib.parse import urlparse

import httpx
import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.agent_sandbox.child import ChildSpec
from teatree.agent_sandbox.grants import GrantScope
from teatree.agent_sandbox.run_places import grant_the_runs_places
from teatree.agents._runner_options import _resolve_task_cwd
from teatree.core.backend_protocols import PrOpenState, PullRequestSpec
from teatree.core.forge_url import LoopAnchorScheme
from teatree.core.management.commands import _ensure_pr as ensure_pr_mod
from teatree.core.management.commands._ensure_pr import create_or_defer_pr
from teatree.core.management.commands._ensure_pr_result import EnsurePrResult
from teatree.core.merge.ticket_resolution import gated_ticket_for_review_task
from teatree.core.modelkit.phases import ARCHITECTURAL_REVIEW_PHASE
from teatree.core.models import (
    AutoReviewDispatch,
    PendingPullRequest,
    PullRequest,
    Rubric,
    Session,
    Task,
    Ticket,
    Worktree,
)
from teatree.core.models.rubric import PHASE_CRITERIA
from teatree.forge_credentials import ForgeCredentialRequest, ForgeTokenResolution, ForgeTokenState
from teatree.loop.scanners.pending_pr import PendingPrDrainScanner
from teatree.seam_default.connectors_facet import ForgeWritesHook
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.types import RawAPIDict
from teatree.utils.disposable_checkout import DISPOSABLE_ROOTS_ENV
from teatree.utils.env import RUN_TASK_ENV, scoped_environ
from teatree.utils.forge import PUSH_TOKEN_ENV
from teatree.utils.git_containment.argv import verb_index
from teatree.utils.git_containment.control_plane import PreparedGit, prepare
from teatree.utils.git_containment.keying import CWD_ROOT_SETTING
from tests._agent_sandbox_bridge_kit import running_bridge
from tests._declared_repos import declare, entry
from tests._git_repo import git_identity_env, make_git_repo, run_git
from tests.teatree_core.pr_command._shared import _MOCK_OVERLAY

pytestmark = pytest.mark.usefixtures("self_reviewed_ship_head", "clean_guard_rails")

_SKILL = Path(__file__).resolve().parents[2] / "skills" / "architectural-review" / "SKILL.md"
_BRANCH = "review-fixes/2026-10-07"
_PR_URL = "https://github.com/souliane/teatree/pull/5149"
_PUBLISH_PROJECT = "example/factory"
_ORIGIN = f"https://github.com/{_PUBLISH_PROJECT}.git"
_OTHER_ORIGIN = "https://github.com/example/other.git"
_PINNED_REMOTE = "teatree-"
_PUBLISH_URL = f"https://github.com/{_PUBLISH_PROJECT}/pull/1"
_WRITER = "factory-test-writer"
_OTHER_LOGIN = "other-test-writer"
_STDIO_FDS = 3
_OVERLAY_NAME_FOR_CWD = "teatree.core.management.commands._worktree_adopt_command._overlay_name_for_cwd"


def _step_3a() -> str:
    text = _SKILL.read_text(encoding="utf-8")
    start = text.index("**3a.**")
    return text[start : text.index("\n4. ", start)]


def test_architectural_review_step_adopts_then_visits_coding_and_never_names_a_ticket() -> None:
    step = _step_3a()

    assert "`t3 <overlay> worktree adopt <abs path> --json`, run from the main clone" in step
    assert "`mcp__teatree__ticket_visit_phase <ticket_id> coding`" in step
    assert "never pass `--ticket`" in step


class _Host:
    forge = "github"

    def current_user(self) -> str:
        return "souliane"

    def is_assignable(self, *, repo: str, login: str) -> bool:
        return True

    def create_pr(self, spec: PullRequestSpec) -> RawAPIDict:
        return {"web_url": _PR_URL}

    def get_pr_open_state(self, *, pr_url: str) -> PrOpenState:
        return PrOpenState.OPEN


class TestArchitecturalReviewStepChain(TestCase):
    """adopt -> visit coding -> ensure-pr records the PR on that ticket, which then owns the rubric."""

    @pytest.fixture(autouse=True)
    def _inject_fixtures(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self._monkeypatch = monkeypatch
        self._tmp = tmp_path

    def _linked_checkout_with_a_commit(self, branch: str = _BRANCH) -> Path:
        origin = self._tmp / "origin.git"
        run_git(self._tmp, "init", "--bare", "-b", "main", str(origin))
        clone = make_git_repo(self._tmp / "teatree-deploy")
        run_git(clone, "remote", "add", "origin", str(origin))
        run_git(clone, "push", "-u", "origin", "main")
        checkout = self._tmp / "architectural-review"
        run_git(clone, "worktree", "add", "-b", branch, "--no-track", str(checkout))
        (checkout / "fix.py").write_text("x = 1\n")
        run_git(checkout, "add", "-A")
        run_git(checkout, "commit", "-m", "fix(core): the pass's own commit")
        return checkout

    def _bystander_tickets(self) -> tuple[Ticket, Ticket]:
        anchor = Ticket.objects.create(overlay="test", issue_url="architectural-review://test")
        catch_all = Ticket.objects.create(overlay="test", issue_url="auto:HEAD")
        sibling = self._tmp / "cold-review"
        sibling.mkdir()
        Worktree.objects.create(
            ticket=catch_all,
            overlay="test",
            repo_path="cold-review",
            branch="HEAD",
            extra={"worktree_path": str(sibling)},
        )
        return anchor, catch_all

    def test_the_pass_pr_lands_on_its_own_ticket_with_the_planning_criterion(self) -> None:
        anchor, catch_all = self._bystander_tickets()
        checkout = self._linked_checkout_with_a_commit()
        adopted = StringIO()

        with patch(_OVERLAY_NAME_FOR_CWD, return_value="test"):
            call_command("worktree", "adopt", str(checkout), "--json", stdout=adopted)
        run_git(checkout, "remote", "set-url", "origin", "https://github.com/souliane/teatree.git")
        ticket = Ticket.objects.get(pk=json.loads(adopted.getvalue())["ticket_id"])
        call_command("lifecycle", "visit-phase", str(ticket.pk), "coding", agent_id="architectural-review-test")
        call_command("lifecycle", "visit-phase", str(ticket.pk), "planning", agent_id="architectural-review-test")
        self._monkeypatch.setattr(ensure_pr_mod, "code_host_for_repo_from_overlay", lambda repo_path: _Host())
        with patch("teatree.core.overlay_loader._discover_overlays", return_value=_MOCK_OVERLAY):
            created = create_or_defer_pr(str(checkout), _BRANCH)

        assert created.get("url") == _PR_URL, created
        assert ticket.issue_url == f"auto:{_BRANCH}"
        assert PullRequest.objects.get(url=_PR_URL).ticket_id == ticket.pk
        dispatch = AutoReviewDispatch.enqueue(
            slug="souliane/teatree", pr_id=5149, head_sha="a" * 40, pr_url=_PR_URL, overlay="test"
        )
        assert dispatch is not None
        assert dispatch.task is not None
        assert gated_ticket_for_review_task(dispatch.task) == ticket
        rubric = Rubric.objects.active_for_ticket(ticket)
        assert rubric is not None
        assert PHASE_CRITERIA["planning"] in set(rubric.criteria.values_list("text", flat=True))
        assert not Worktree.objects.filter(ticket=anchor).exists()
        assert Worktree.objects.filter(ticket=catch_all).count() == 1

    def _review_run(self, phase: str = ARCHITECTURAL_REVIEW_PHASE) -> Task:
        anchor = Ticket.objects.create(overlay="test", issue_url=LoopAnchorScheme.ARCHITECTURAL_REVIEW.url("test"))
        task = Task.objects.create(ticket=anchor, session=Session.objects.create(ticket=anchor), phase=phase)
        self._monkeypatch.setenv(RUN_TASK_ENV, str(task.pk))
        declare(
            self._monkeypatch,
            [entry("teatree-deploy", _PUBLISH_PROJECT, forge="github")],
            factory_repo="teatree-deploy",
        )
        return task

    def test_a_review_cannot_publish_from_another_branch(self) -> None:
        self._review_run()
        self._monkeypatch.chdir(self._linked_checkout_with_a_commit())

        published = call_command("pr", "publish-review", stdout=StringIO())

        assert "this review's branch" in published.get("error", "")

    def test_another_phase_cannot_publish_a_review(self) -> None:
        self._review_run("coding")

        published = call_command("pr", "publish-review", stdout=StringIO())

        assert "architectural review run" in published.get("error", "")


@dataclass
class _ForgeTransport:
    origin: Path
    checkout: Path
    branch: str
    token: str = _WRITER
    push_refused: bool = False
    leave_old_head: bool = False
    probe_unreadable: bool = False
    readback_unreadable: bool = False
    change_origin_on_probe: bool = False
    move_head_on_probe: bool = False
    allow_other_login: bool = False
    created: int = 0
    pushes: int = 0

    @property
    def head(self) -> str:
        return run_git(self.origin, "rev-parse", "--verify", f"refs/heads/{self.branch}", check=False)

    def prepare(
        self, cmd: Sequence[str], *, env: dict[str, str] | None, cwd: str | Path | None, timeout: float | None
    ) -> PreparedGit:
        prepared = prepare(cmd, env=env, cwd=cwd, timeout=timeout)
        at = verb_index(cmd)
        if at is None or cmd[at] not in {"ls-remote", "fetch", "push"} or "--get-url" in cmd:
            return prepared
        named = {"origin", _ORIGIN, _OTHER_ORIGIN}
        target = next((arg for arg in cmd[at + 1 :] if arg in named or arg.startswith(_PINNED_REMOTE)), "")
        if not target:
            return prepared
        if target.startswith(_PINNED_REMOTE):
            remote = (env or {}).get("FACTORY_PUSH_REMOTE_URL", "")
        else:
            remote = run_git(self.checkout, "remote", "get-url", "origin") if target == "origin" else target
        assert remote == _ORIGIN, cmd
        if cmd[at] == "push":
            assert (env or {}).get(PUSH_TOKEN_ENV["github"]) == _WRITER
            self.pushes += 1
            if self.push_refused:
                return prepared._replace(argv=["false"])
            if self.leave_old_head:
                return prepared._replace(argv=["true"])
        return prepared._replace(argv=[str(self.origin) if arg == target else arg for arg in prepared.argv])

    def credential(self, request: ForgeCredentialRequest) -> ForgeTokenResolution:
        return ForgeTokenResolution(
            request.credential,
            "test",
            ForgeTokenState.TOKEN if self.token else ForgeTokenState.UNSET,
            token=self.token,
        )

    def request(
        self, method: str, url: str, *, token: str, payload: Mapping[str, object] | None = None, raw: bool = False
    ) -> httpx.Response:
        assert not raw
        path = urlparse(url).path
        status, body = self._reply(method, path, token, payload)
        return httpx.Response(status, json=body, request=httpx.Request(method, url))

    def _reply(self, method: str, path: str, token: str, payload: Mapping[str, object] | None) -> tuple[int, object]:
        base = f"/repos/{_PUBLISH_PROJECT}"
        if token != _WRITER and not self.allow_other_login:
            return 403, {}
        if method == "POST" and path == f"{base}/pulls":
            assert payload is not None
            assert payload["head"] == self.branch
            self.created += 1
            return 201, {"number": 1, "html_url": _PUBLISH_URL}
        if path == f"{base}/pulls":
            return self._probe()
        if path == f"{base}/pulls/1":
            if self.readback_unreadable:
                return 503, {}
            return 200, {"state": "open", "head": {"sha": self.head, "ref": self.branch}}
        repository = {"full_name": _PUBLISH_PROJECT, "default_branch": "main", "private": False}
        return {base: (200, repository), "/user": (200, {"login": "factory"})}.get(path, (404, {}))

    def _probe(self) -> tuple[int, object]:
        if self.change_origin_on_probe:
            run_git(self.checkout, "remote", "set-url", "origin", _OTHER_ORIGIN)
            self.change_origin_on_probe = False
        if self.move_head_on_probe:
            run_git(self.origin, "update-ref", f"refs/heads/{self.branch}", "main")
            self.move_head_on_probe = False
        if self.probe_unreadable:
            return 503, {}
        return 200, [{"html_url": _PUBLISH_URL}] if self.created else []


class TestArchitecturalReviewPublication(TestCase):
    @pytest.fixture(autouse=True)
    def _setup(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        self.monkeypatch = monkeypatch
        self.root = tmp_path
        monkeypatch.setenv("T3_OVERLAY_NAME", "test")
        monkeypatch.setenv(DISPOSABLE_ROOTS_ENV, "")
        declare(monkeypatch, [entry("factory", _PUBLISH_PROJECT, forge="github")], factory_repo="factory")
        overlays = {**_MOCK_OVERLAY, FACTORY_OVERLAY: _MOCK_OVERLAY["test"]}
        self.enterContext(patch("teatree.core.overlay_loader._discover_overlays", return_value=overlays))

    def setUp(self) -> None:
        # Rows made here roll back with the test; a fixture runs before the test's transaction opens.
        self.anchor, _ = Ticket.objects.get_or_create(
            overlay="test", issue_url=LoopAnchorScheme.ARCHITECTURAL_REVIEW.url("test")
        )
        self.task = Task.objects.create(
            ticket=self.anchor, session=Session.objects.create(ticket=self.anchor), phase=ARCHITECTURAL_REVIEW_PHASE
        )
        self.monkeypatch.setenv(RUN_TASK_ENV, str(self.task.pk))

    def test_dispatch_allocates_the_review_branch_through_the_workspace_bridge(self) -> None:
        with running_bridge() as bridge:
            workspace = bridge.cwd.parent
            deployed_clone = make_git_repo(bridge.src / "deployed")
            clone = make_git_repo(workspace / _PUBLISH_PROJECT)
            run_git(clone, "remote", "add", "origin", _ORIGIN)
            self.monkeypatch.setenv("T3_REPO", str(deployed_clone))
            self.monkeypatch.setenv("T3_WORKSPACE_DIR", str(workspace))
            self.monkeypatch.setenv(CWD_ROOT_SETTING, str(workspace))
            token = bridge.grants.mint(
                task_id=self.task.pk,
                mcp_flags=(),
                lifetime_seconds=60,
                scope=GrantScope(phase=ARCHITECTURAL_REVIEW_PHASE),
            )
            starts_in = Path(_resolve_task_cwd(self.task) or "")
            grant_the_runs_places(bridge.grants, token, starts_in)
            child = bridge.server._admit(
                {
                    "token": token,
                    "kind": "t3",
                    "argv": ["teatree", "pr", "publish-review", "--branch-name"],
                    "cwd": str(starts_in),
                },
                _STDIO_FDS,
            )
            assert isinstance(child, ChildSpec)
            assert child.cwd == clone
            assert run_git(child.cwd, "rev-parse", "--show-toplevel") == str(clone)
            self.monkeypatch.chdir(child.cwd)
            with scoped_environ(child.env):
                branch = call_command("pr", "publish-review", branch_name=True, stdout=StringIO())
            assert branch.endswith(f"review-{self.task.pk}")
            self.monkeypatch.chdir(self.root)

    def _publication(self) -> _ForgeTransport:
        branch = call_command("pr", "publish-review", branch_name=True, stdout=StringIO())
        origin = make_git_repo(self.root / "origin.git", bare=True, initial_commit=False)
        clone = make_git_repo(self.root / "factory")
        run_git(clone, "remote", "add", "origin", str(origin))
        run_git(clone, "push", "-u", "origin", "main")
        checkout = self.root / "review"
        run_git(clone, "worktree", "add", "-b", branch, "--no-track", str(checkout))
        self._commit(checkout)
        run_git(clone, "remote", "set-url", "origin", _ORIGIN)
        self.monkeypatch.chdir(checkout)
        fake = _ForgeTransport(origin, checkout, branch)
        self.monkeypatch.setattr("teatree.utils.run.prepare", fake.prepare)
        self.monkeypatch.setattr("teatree.forge_credentials._provider", fake.credential)
        self.monkeypatch.setattr("teatree.backends.github.api._request", fake.request)
        self.monkeypatch.setattr(_MOCK_OVERLAY["test"], "forge_writes", ForgeWritesHook())
        self.monkeypatch.setattr(type(_MOCK_OVERLAY["test"].config), "get_github_token", lambda _: _OTHER_LOGIN)
        return fake

    @staticmethod
    def _commit(checkout: Path) -> None:
        (checkout / "finding.txt").write_text(run_git(checkout, "rev-parse", "HEAD"))
        run_git(checkout, "add", "finding.txt")
        subprocess.run(
            [
                shutil.which("git") or "/usr/bin/git",
                "-C",
                str(checkout),
                "commit",
                "-m",
                "fix(core): review finding",
                "-m",
                "## What\nRecord the finding.\n\n## Why\nKeep the review current.",
            ],
            env={
                **git_identity_env(),
                "GIT_AUTHOR_EMAIL": "1+factory@users.noreply.github.com",
                "GIT_COMMITTER_EMAIL": "1+factory@users.noreply.github.com",
            },
            check=True,
            capture_output=True,
        )

    @staticmethod
    def _publish() -> EnsurePrResult:
        output = StringIO()
        result = call_command("pr", "publish-review", stdout=output)
        assert json.loads(output.getvalue()) == result
        return cast("EnsurePrResult", result)

    def test_the_git_writer_also_opens_and_verifies_the_pr(self) -> None:
        forge = self._publication()
        result = self._publish()

        assert result.get("url") == _PUBLISH_URL, result
        assert result["pushed_sha"] == forge.head == run_git(forge.checkout, "rev-parse", "HEAD")
        assert forge.pushes == forge.created == 1
        ticket = Ticket.objects.get(issue_url=f"auto:{forge.branch}")
        assert PullRequest.objects.get(url=_PUBLISH_URL).ticket_id == ticket.pk
        assert Worktree.objects.get(ticket=ticket).worktree_path == str(forge.checkout)
        assert "coding" in ticket.aggregate_phase_records()[0]

    def test_pr_creation_refuses_a_destination_changed_after_the_probe(self) -> None:
        forge = self._publication()
        forge.allow_other_login = True
        forge.change_origin_on_probe = True
        result = self._publish()

        assert "destination changed" in result.get("error", ""), result
        assert forge.created == 0

    def test_pr_creation_stops_if_the_remote_head_moves_after_the_probe(self) -> None:
        forge = self._publication()
        forge.allow_other_login = True
        forge.move_head_on_probe = True
        result = self._publish()

        assert result.get("error"), result
        assert forge.created == 0

    def test_a_readback_failure_is_retried_and_recorded_without_a_second_create(self) -> None:
        forge = self._publication()
        forge.allow_other_login = True
        forge.readback_unreadable = True
        result = self._publish()
        assert result.get("error"), result
        assert forge.created == 1
        assert not PullRequest.objects.filter(url=_PUBLISH_URL).exists()
        forge.readback_unreadable = False

        assert PendingPrDrainScanner._drain_one(PendingPullRequest.objects.get(branch=forge.branch))
        assert forge.created == 1
        assert PullRequest.objects.get(url=_PUBLISH_URL).ticket.issue_url == f"auto:{forge.branch}"
        assert not PendingPullRequest.objects.filter(branch=forge.branch).exists()

    def test_the_drain_cannot_open_an_earlier_head_after_a_refused_push(self) -> None:
        forge = self._publication()
        forge.allow_other_login = True
        forge.probe_unreadable = True
        assert self._publish().get("error")
        old_head = forge.head
        self._commit(forge.checkout)
        forge.push_refused = True
        forge.probe_unreadable = False

        assert self._publish().get("error")
        assert forge.head == old_head
        assert not PendingPrDrainScanner._drain_one(PendingPullRequest.objects.get(branch=forge.branch))
        assert forge.created == 0

    def test_a_missing_credential_refuses_before_sending_git(self) -> None:
        forge = self._publication()
        forge.token = ""

        assert "github_token_pass_key" in self._publish().get("error", "")
        assert forge.pushes == forge.created == 0

    def test_a_wrong_push_destination_is_refused(self) -> None:
        forge = self._publication()
        run_git(forge.checkout, "remote", "set-url", "--push", "origin", _OTHER_ORIGIN)

        assert self._publish().get("error")
        assert forge.pushes == forge.created == 0

    def test_an_unreadable_destination_is_refused(self) -> None:
        forge = self._publication()
        run_git(forge.checkout, "remote", "remove", "origin")

        assert self._publish().get("error")
        assert forge.pushes == forge.created == 0

    def test_a_push_that_does_not_land_its_head_cannot_open_a_pr(self) -> None:
        forge = self._publication()
        run_git(forge.origin, "update-ref", f"refs/heads/{forge.branch}", "main")
        forge.allow_other_login = True
        forge.leave_old_head = True

        assert "not the judged commit" in self._publish().get("error", "")
        assert forge.pushes == 1
        assert forge.created == 0

    def test_an_unreadable_pr_probe_keeps_the_obligation(self) -> None:
        forge = self._publication()
        forge.allow_other_login = True
        forge.probe_unreadable = True

        assert self._publish().get("error")
        assert PendingPullRequest.objects.filter(branch=forge.branch).exists()
        assert forge.head
        assert forge.created == 0


def test_both_publishers_adopt_a_branch_ticket_through_one_operation() -> None:
    root = _SKILL.parents[2] / "src" / "teatree" / "core"
    commands = root / "management" / "commands"
    for file in ("_ensure_pr_self_review.py", "_pr_architectural_review.py"):
        tree = ast.parse((commands / file).read_text())
        invoked = {
            node.func.id for node in ast.walk(tree) if isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
        }
        assert "adopt_branch_ticket" in invoked
        assert "synthetic_branch_ticket" not in invoked
