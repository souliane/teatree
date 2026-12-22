"""Tests for the e2e management command."""

import fcntl
import json
import os
import re
import shutil
import socket
import subprocess
import tempfile
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager, nullcontext
from dataclasses import replace
from io import StringIO
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.test import TestCase, override_settings

import teatree.config as config_mod
import teatree.core.backend_factory as backend_factory_mod
import teatree.core.management.commands._e2e_discovery as e2e_disc_mod
import teatree.core.management.commands._e2e_resolvers as _resolvers_mod
import teatree.core.management.commands._e2e_runners as e2e_runners_mod
import teatree.core.management.commands._e2e_specs_checkout as e2e_specs_mod
import teatree.core.management.commands.e2e as e2e_mod
import teatree.utils.run as utils_run_mod
from teatree.core.e2e_scenario import ServedFrontend
from teatree.core.intake.e2e_workitem import load_recipe
from teatree.core.intake.resolve import (
    TicketIdentityCollisionError,
    WorkspaceOwnerCollisionError,
    WorktreeNotFoundError,
    WorktreePathConflictError,
)
from teatree.core.management.commands._e2e_run_result import BrowserRunResult
from teatree.core.modelkit.e2e_lane import E2eLane
from teatree.core.models import Ticket, Worktree
from tests._test_home import home_under
from tests.teatree_core.management_commands._overlays import (
    _DERIVED_BASE_URL_OVERLAY,
    _EXTERNAL_RUNNER_OVERLAY,
    _INFER_EXTERNAL_OVERLAY,
    _INFER_PROJECT_OVERLAY,
    _OVERLAY_REPO_OVERLAY,
    _PLAYWRIGHT_ARGS_OVERLAY,
    _PROJECT_RUNNER_OVERLAY,
    _UNCONFIGURED_OVERLAY,
    FULL_OVERLAY,
    MINIMAL_OVERLAY,
    PROVENANCE_OVERLAY,
    SETTINGS,
    FullE2E,
    _patch_overlays,
)

pytestmark = pytest.mark.filterwarnings(
    "ignore:In Typer, only the parameter 'autocompletion' is supported.*:DeprecationWarning",
)


@pytest.fixture(autouse=True)
def _published_port_host_is_localhost() -> Iterator[None]:
    """Pin the docker-host name, which is not what this module is about.

    ``host_published_port_host`` probes for a host alias and answers the bridge
    gateway when the caller is itself containerized — which the suite IS in CI. The
    resolution has its own tests; leaving it live here would make every ``BASE_URL``
    assertion depend on where the suite happens to run.
    """
    with patch.object(_resolvers_mod, "host_published_port_host", return_value="localhost"):
        yield


_GIT = shutil.which("git") or "git"


def _popen_for(result: MagicMock) -> MagicMock:
    """Wrap a ``MagicMock(returncode=N)`` into a ``Popen`` context-manager mock.

    ``run_streamed`` now drives ``Popen``: it tees ``proc.stderr`` then reads
    ``proc.wait()``. The returned mock records the ``Popen(cmd, env=...)`` call
    (so ``call_args[0][0]`` / ``call_args[1]["env"]`` assertions keep working)
    and yields a proc whose ``wait()`` returns the original mock's returncode.
    """
    proc = MagicMock()
    status = "1 failed" if result.returncode else "1 passed"
    proc.stdout = iter(["collected 1 item\n", f"{status} in 1.0s\n"])
    proc.stderr = iter(getattr(result, "_streamed_stderr", ()) or ())
    ctx = MagicMock()
    ctx.__enter__.return_value = proc
    ctx.__exit__.return_value = False
    process = MagicMock(return_value=ctx)

    def finish() -> int:
        env = process.call_args.kwargs["env"] or {}
        code = int(result.returncode)
        destination = env.get("T3_PLAYWRIGHT_COUNTS_FILE")
        if destination and not Path(destination).exists():
            Path(destination).write_text(json.dumps({"failed" if code else "passed": 1}), encoding="utf-8")
        return code

    proc.wait.side_effect = finish
    return process


def _git(cwd: Path, *args: str) -> None:
    subprocess.run([_GIT, "-C", str(cwd), *args], capture_output=True, text=True, check=True)


def _make_upstream_with_branches(base: Path, branches: tuple[str, ...]) -> Path:
    """Create a real upstream repo carrying *branches*; return its path (the clone URL)."""
    upstream = base / "upstream"
    upstream.mkdir()
    _git(upstream, "init", "-q", "-b", "main")
    _git(upstream, "config", "user.email", "t@example.com")
    _git(upstream, "config", "user.name", "Test")
    (upstream / "e2e").mkdir()
    (upstream / "e2e" / "playwright.config.ts").write_text("export default {};\n")
    _git(upstream, "add", "-A")
    _git(upstream, "commit", "-q", "-m", "init")
    for branch in branches:
        _git(upstream, "branch", branch)
    return upstream


class TestE2eTriggerCi(TestCase):
    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_triggers_pipeline(self) -> None:
        mock_ci = MagicMock()
        mock_ci.trigger_pipeline.return_value = {"pipeline_id": 123}

        with patch.object(backend_factory_mod, "ci_service_from_overlay", return_value=mock_ci):
            result = cast("dict[str, object]", call_command("e2e", "trigger-ci"))

        assert result == {"pipeline_id": 123}
        mock_ci.trigger_pipeline.assert_called_once_with(
            project="test/e2e-project",
            ref="main",
            variables={"E2E": "true"},
        )

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_with_branch_override(self) -> None:
        mock_ci = MagicMock()
        mock_ci.trigger_pipeline.return_value = {"pipeline_id": 456}

        with patch.object(backend_factory_mod, "ci_service_from_overlay", return_value=mock_ci):
            cast("dict[str, object]", call_command("e2e", "trigger-ci", branch="feature-branch"))

        mock_ci.trigger_pipeline.assert_called_once_with(
            project="test/e2e-project",
            ref="feature-branch",
            variables={"E2E": "true"},
        )

    @_patch_overlays(MINIMAL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_no_config_exits_nonzero(self) -> None:
        with pytest.raises(SystemExit) as exc_info:
            call_command("e2e", "trigger-ci")

        assert exc_info.value.code == 1

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_no_ci_service_exits_nonzero(self) -> None:
        with (
            patch.object(backend_factory_mod, "ci_service_from_overlay", return_value=None),
            pytest.raises(SystemExit) as exc_info,
        ):
            call_command("e2e", "trigger-ci")

        assert exc_info.value.code == 1


class TestE2eProject(TestCase):
    @_patch_overlays(FULL_OVERLAY)
    def test_whole_project_suite_refuses_a_registered_spec_without_lane_settings(self) -> None:
        spec = "e2e/test_checkout.py"
        stderr = StringIO()
        with (
            patch.object(FullE2E, "spec_paths", return_value=(spec,)),
            patch.object(FullE2E, "run_provenance", return_value="checkout"),
            patch.object(utils_run_mod, "Popen", _popen_for(MagicMock(returncode=1))) as child,
            pytest.raises(SystemExit) as refused,
        ):
            call_command("e2e", "project", target="dev", docker=False, stderr=stderr)
        assert refused.value.code == 2
        assert "No E2E settings for lane 'checkout'" in stderr.getvalue()
        child.assert_not_called()

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_refuses_stack_target_before_running(self) -> None:
        stderr = StringIO()
        with (
            patch.object(_resolvers_mod, "resolve_worktree", return_value=None),
            patch.object(e2e_runners_mod, "run_project_suite") as run_suite,
            pytest.raises(SystemExit) as exc_info,
        ):
            call_command("e2e", "project", target="stack", docker=False, stderr=stderr)

        assert exc_info.value.code == 2
        assert "--target stack is only supported by the external runner" in stderr.getvalue()
        run_suite.assert_not_called()

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_runs_playwright_locally(self) -> None:
        mock_result = MagicMock(returncode=0)
        with (
            patch.object(_resolvers_mod, "resolve_worktree", return_value=None),
            patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
        ):
            result = cast("str", call_command("e2e", "project", docker=False))

        assert "passed" in result
        cmd = mock_run.call_args[0][0]
        assert "pytest" in cmd
        assert "e2e/" in cmd

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_reports_failure(self) -> None:
        mock_result = MagicMock(returncode=1)
        with (
            patch.object(_resolvers_mod, "resolve_worktree", return_value=None),
            patch.object(utils_run_mod, "Popen", _popen_for(mock_result)),
            pytest.raises(SystemExit) as exc_info,
        ):
            call_command("e2e", "project", docker=False)

        assert exc_info.value.code == 1

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_ci_env_is_set_and_headed_cannot_be_requested(self) -> None:
        """Every run is headless, and there is no flag left to ask otherwise.

        ``--headed`` used to be requestable AND deleted ``CI=1`` when it was, so a
        run that opened a window on the owner's desktop also stopped matching what
        CI executes. Both halves are gone: the flag is refused by the CLI, so the
        one env every run gets is the CI one.
        """
        mock_result = MagicMock(returncode=0)
        with (
            patch.object(_resolvers_mod, "resolve_worktree", return_value=None),
            patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
        ):
            call_command("e2e", "project", docker=False)

        assert mock_run.call_args[1].get("env", {}).get("CI") == "1"

        with pytest.raises(TypeError):
            call_command("e2e", "project", headed=True, docker=False)

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_custom_test_path(self) -> None:
        """e2e project uses the specified test path instead of e2e/."""
        mock_result = MagicMock(returncode=0)
        with (
            patch.object(_resolvers_mod, "resolve_worktree", return_value=None),
            patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
        ):
            call_command("e2e", "project", test_path="tests/e2e/test_login.py", docker=False)

        cmd = mock_run.call_args[0][0]
        assert "tests/e2e/test_login.py" in cmd
        assert "e2e/" not in cmd

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_docker_passes_test_path_and_update_snapshots(self) -> None:
        """Docker path forwards --test-path and --update-snapshots to the e2e service."""
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp)
            (wt / "dev").mkdir()
            (wt / "dev" / "docker-compose.yml").touch()

            mock_result = MagicMock(returncode=0)
            with (
                patch.object(
                    _resolvers_mod,
                    "resolve_worktree",
                    return_value=Worktree(extra={"worktree_path": str(wt)}),
                ),
                patch.object(e2e_runners_mod, "running_in_a_container", return_value=False),
                patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
            ):
                call_command(
                    "e2e",
                    "project",
                    test_path="e2e/test_smoke.py::test_smoke",
                    update_snapshots=True,
                )

            cmd = mock_run.call_args[0][0]
            assert "docker" in cmd
            assert "e2e/test_smoke.py::test_smoke" in cmd
            assert "--update-snapshots" in cmd


class TestE2eRunWorkItem(TestCase):
    """``t3 <ov> e2e run <work-item>`` — #794 single-command MVP.

    Resolves the work item by its Ticket natural key, applies the default
    environment ladder, runs the existing workspace as-is or emits a precise
    readiness failure naming the exact provisioning gap, and records run
    provenance on the durable recipe.
    """

    def setUp(self) -> None:
        # ``run_work_item`` sets ``os.environ["T3_ORIG_CWD"]`` as a live-process
        # side effect (fine for the short-lived CLI, a cross-test leak under
        # pytest). Snapshot + restore the whole environment around each test so
        # the addition is stripped afterwards and never pollutes a shared shard.
        super().setUp()
        env_patch = patch.dict(os.environ, clear=False)
        env_patch.start()
        self.addCleanup(env_patch.stop)

    def _git(self, path: Path, *args: str) -> None:
        subprocess.run([_GIT, "-C", str(path), *args], check=True, capture_output=True, text=True)

    def _make_repo(self, path: Path) -> str:
        path.mkdir(parents=True, exist_ok=True)
        self._git(path, "init", "-q", "-b", "main")
        self._git(path, "config", "user.email", "t@t.test")
        self._git(path, "config", "user.name", "T")
        (path / "f").write_text("x")
        self._git(path, "add", "-A")
        self._git(path, "commit", "-q", "-m", "c0")
        return subprocess.run(
            [_GIT, "-C", str(path), "rev-parse", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        ).stdout.strip()

    @_patch_overlays(_PROJECT_RUNNER_OVERLAY)
    @override_settings(**SETTINGS)
    def test_a_project_stopped_after_one_failure_records_partial_work_item_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as root:
            checkout = Path(root) / "backend"
            sha = self._make_repo(checkout)
            ticket = Ticket.objects.create(overlay="test", issue_url="https://github.com/o/r/issues/851")
            Worktree.objects.create(
                ticket=ticket,
                overlay="test",
                repo_path="backend",
                branch="feat",
                extra={"worktree_path": str(checkout)},
            )
            process = _popen_for(MagicMock(returncode=1))
            process.return_value.__enter__.return_value.stdout = iter(
                [
                    "collected 3 items\n",
                    "!!!!!!!! stopping after 1 failures !!!!!!!!\n",
                    "==== 1 failed in 0.03s ====\n",
                ]
            )
            with patch.object(utils_run_mod, "Popen", process), pytest.raises(SystemExit) as failure:
                call_command("e2e", "run", "851", docker=False, target="local")

        assert failure.value.code == 1
        recipe = load_recipe(Ticket.objects.get(pk=ticket.pk))
        assert recipe.last_run is not None
        assert recipe.last_run["result"] == "partial"
        assert recipe.last_run["per_repo_shas"] == {"backend": sha}
        assert all(repo.last_green_sha != sha for repo in recipe.repos)

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_existing_workspace_runs_and_records_green_provenance(self) -> None:
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(str(d), ignore_errors=True))
        wt_dir = d / "backend"
        sha = self._make_repo(wt_dir)
        ticket = Ticket.objects.create(overlay="test", issue_url="https://github.com/o/r/issues/794")
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="backend",
            branch="feat",
            extra={"worktree_path": str(wt_dir)},
        )

        with patch.object(e2e_mod.Command, "_dispatch_runner", return_value="E2E passed.") as run_existing:
            result = cast("str", call_command("e2e", "run", "794"))

        assert "passed" in result.lower()
        run_existing.assert_called_once()
        recipe = load_recipe(Ticket.objects.get(pk=ticket.pk))
        assert recipe.last_run is not None
        assert recipe.last_run["result"] == "green"
        assert recipe.last_run["per_repo_shas"] == {"backend": sha}

        previous = recipe.last_run.copy()
        stderr = StringIO()

        def missing_browser(*_args: object, **_kwargs: object) -> str:
            return BrowserRunResult(1, "environment", "Chrome unavailable").report(stderr.write)

        with patch.object(e2e_mod.Command, "_dispatch_runner", missing_browser), pytest.raises(SystemExit):
            call_command("e2e", "run", "794", stderr=stderr)
        assert "Chrome unavailable" in stderr.getvalue()
        assert load_recipe(Ticket.objects.get(pk=ticket.pk)).last_run == previous

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_run_uses_unique_recorded_artifacts_without_leaking_process_cwd(self) -> None:
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(d, ignore_errors=True))
        wt_dir = d / "backend"
        self._make_repo(wt_dir)
        ticket = Ticket.objects.create(overlay="test", issue_url="https://github.com/o/r/issues/4797")
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="backend",
            branch="feat",
            extra={"worktree_path": str(wt_dir)},
        )
        original_cwd = os.environ.get("T3_ORIG_CWD")
        roots = []
        with patch.object(e2e_mod.Command, "_dispatch_runner", return_value="E2E passed.") as dispatch:
            for _ in range(2):
                call_command("e2e", "run", "4797")
                actual_root = dispatch.call_args.kwargs.get("artifacts_dir")
                assert actual_root, "The runner must receive its allocated run-specific artifact directory"
                assert Path(actual_root).is_dir()
                assert not Path(actual_root).is_relative_to(wt_dir)
                recipe = load_recipe(Ticket.objects.get(pk=ticket.pk))
                assert recipe.last_run is not None
                assert recipe.last_run["artifacts_dir"] == actual_root
                assert os.environ.get("T3_ORIG_CWD") == original_cwd
                roots.append(actual_root)
        assert roots[0] != roots[1]

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_stack_target_is_recorded_truthfully(self) -> None:
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(str(d), ignore_errors=True))
        wt_dir = d / "backend"
        self._make_repo(wt_dir)
        ticket = Ticket.objects.create(overlay="test", issue_url="https://github.com/o/r/issues/795")
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="backend",
            branch="feat",
            extra={"worktree_path": str(wt_dir)},
        )

        with patch.object(e2e_mod.Command, "_dispatch_runner", return_value="E2E passed."):
            call_command("e2e", "run", "795", target="stack")

        recipe = load_recipe(Ticket.objects.get(pk=ticket.pk))
        assert recipe.last_run is not None
        assert recipe.last_run["env"] == "stack"

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_stack_target_runs_and_records_without_a_local_workspace(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://github.com/o/r/issues/4796")
        ticket.repos = ["backend"]
        ticket.save(update_fields=["repos"])

        with patch.object(e2e_mod.Command, "_dispatch_runner", return_value="E2E passed.") as dispatch:
            call_command("e2e", "run", "4796", target="stack")

        dispatch.assert_called_once()
        recipe = load_recipe(Ticket.objects.get(pk=ticket.pk))
        assert recipe.last_run is not None
        assert recipe.last_run["env"] == "stack"
        assert recipe.last_run["result"] == "green"
        assert recipe.last_run["per_repo_shas"] == {}

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_no_workspace_emits_precise_readiness_failure_naming_the_ref(self) -> None:
        ticket = Ticket.objects.create(overlay="test", issue_url="https://github.com/o/r/issues/55")
        ticket.repos = ["backend"]
        ticket.save(update_fields=["repos"])

        with pytest.raises(SystemExit) as exc:
            call_command("e2e", "run", "55")

        assert exc.value.code != 0

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_unknown_work_item_fails_clearly(self) -> None:
        with pytest.raises(SystemExit) as exc:
            call_command("e2e", "run", "https://github.com/o/r/issues/99999")

        assert exc.value.code != 0

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_failed_run_records_red_provenance_then_re_raises(self) -> None:
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(str(d), ignore_errors=True))
        wt_dir = d / "backend"
        sha = self._make_repo(wt_dir)
        ticket = Ticket.objects.create(overlay="test", issue_url="https://github.com/o/r/issues/77")
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="backend",
            branch="feat",
            extra={"worktree_path": str(wt_dir)},
        )

        with (
            patch.object(e2e_mod.Command, "_dispatch_runner", side_effect=SystemExit(3)),
            pytest.raises(SystemExit) as exc,
        ):
            call_command("e2e", "run", "77")

        assert exc.value.code == 3
        from teatree.core.intake.e2e_workitem import load_recipe

        recipe = load_recipe(Ticket.objects.get(pk=ticket.pk))
        assert recipe.last_run is not None
        assert recipe.last_run["result"] == "red"
        assert recipe.last_run["per_repo_shas"] == {"backend": sha}

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_unreadable_repo_sha_is_recorded_empty_not_crash(self) -> None:
        # The worktree dir exists (reconcile says "existing") but is not a
        # git repo → head_sha raises; provenance records "" not a crash.
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(str(d), ignore_errors=True))
        wt_dir = d / "backend"
        wt_dir.mkdir(parents=True)
        ticket = Ticket.objects.create(overlay="test", issue_url="https://github.com/o/r/issues/88")
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="backend",
            branch="feat",
            extra={"worktree_path": str(wt_dir)},
        )

        with patch.object(e2e_mod.Command, "_dispatch_runner", return_value="E2E passed."):
            call_command("e2e", "run", "88")

        from teatree.core.intake.e2e_workitem import load_recipe

        recipe = load_recipe(Ticket.objects.get(pk=ticket.pk))
        assert recipe.last_run is not None
        assert recipe.last_run["per_repo_shas"] == {"backend": ""}

    def _provision_workspace(self, issue: str) -> Ticket:
        d = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(str(d), ignore_errors=True))
        wt_dir = d / "backend"
        self._make_repo(wt_dir)
        ticket = Ticket.objects.create(overlay="test", issue_url=f"https://github.com/o/r/issues/{issue}")
        Worktree.objects.create(
            ticket=ticket,
            overlay="test",
            repo_path="backend",
            branch="feat",
            extra={"worktree_path": str(wt_dir)},
        )
        return ticket

    @_patch_overlays(PROVENANCE_OVERLAY)
    @override_settings(**SETTINGS)
    def test_green_run_records_spec_path_and_overlay_resolved_manifest_entry(self) -> None:
        ticket = self._provision_workspace("272")
        spec = "e2e/specs/tenant-a/workflow/feature-x.spec.ts"

        with patch.object(e2e_mod.Command, "_dispatch_runner", return_value="E2E passed."):
            call_command("e2e", "run", "272", test_path=spec)

        from teatree.core.intake.e2e_workitem import load_recipe

        recipe = load_recipe(Ticket.objects.get(pk=ticket.pk))
        assert recipe.last_run is not None
        assert recipe.last_run["result"] == "green"
        assert recipe.last_run["spec_path"] == spec
        assert recipe.last_run["manifest_entry"] == "feature-x-lane"

    @_patch_overlays(PROVENANCE_OVERLAY)
    @override_settings(**SETTINGS)
    def test_failed_run_also_records_spec_provenance(self) -> None:
        ticket = self._provision_workspace("273")
        spec = "e2e/specs/tenant-b/workflow/feature-y.spec.ts"

        with (
            patch.object(e2e_mod.Command, "_dispatch_runner", side_effect=SystemExit(3)),
            pytest.raises(SystemExit),
        ):
            call_command("e2e", "run", "273", test_path=spec)

        from teatree.core.intake.e2e_workitem import load_recipe

        recipe = load_recipe(Ticket.objects.get(pk=ticket.pk))
        assert recipe.last_run is not None
        assert recipe.last_run["result"] == "red"
        assert recipe.last_run["spec_path"] == spec
        assert recipe.last_run["manifest_entry"] == "feature-y-lane"

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_overlay_without_manifest_records_no_manifest_entry(self) -> None:
        ticket = self._provision_workspace("274")
        spec = "e2e/specs/misc/smoke.spec.ts"

        with patch.object(e2e_mod.Command, "_dispatch_runner", return_value="E2E passed."):
            call_command("e2e", "run", "274", test_path=spec)

        from teatree.core.intake.e2e_workitem import load_recipe

        recipe = load_recipe(Ticket.objects.get(pk=ticket.pk))
        assert recipe.last_run is not None
        assert recipe.last_run["spec_path"] == spec
        assert "manifest_entry" not in recipe.last_run


class _ResolvedSpecsDir(TestCase):
    """Hand ``e2e external`` a resolved specs directory instead of cloning one.

    Specs resolution itself is covered by
    :class:`TestResolveExternalSpecsPathOverlayRepo`; the cases below are about
    what the runner does once a working directory exists.
    """

    def setUp(self) -> None:
        super().setUp()
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.specs_dir = Path(tmp) / "specs"
        self.specs_dir.mkdir()
        self.enterContext(
            patch.object(e2e_runners_mod, "resolve_external_specs_path", return_value=nullcontext(self.specs_dir)),
        )


class _RegisteredCheckoutTestCase(TestCase):
    """Runs ``t3 e2e`` from a registered checkout, as an operator does, whatever the suite's own cwd is."""

    def setUp(self) -> None:
        super().setUp()
        checkout = tempfile.TemporaryDirectory()
        self.addCleanup(checkout.cleanup)
        ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/e2e-invocation-cwd")
        Worktree.objects.create(
            overlay="test",
            ticket=ticket,
            repo_path="backend",
            branch="feature",
            extra={"worktree_path": checkout.name},
            state=Worktree.State.SERVICES_UP,
        )
        invocation = patch.dict("os.environ", {"T3_ORIG_CWD": checkout.name})
        invocation.start()
        self.addCleanup(invocation.stop)
        published_port = patch.object(e2e_disc_mod, "get_service_port", return_value=4200)
        published_port.start()
        self.addCleanup(published_port.stop)


class TestE2eExternalUnresolvable(_RegisteredCheckoutTestCase):
    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_no_specs_source_configured_raises_system_exit_1(self) -> None:
        """An overlay declaring no e2e repo, with no --repo, must stop the caller.

        Regression: returning the message exited 0, so an
        unconfigured E2E external run looked green.
        """
        with pytest.raises(SystemExit) as exc_info:
            call_command("e2e", "external")
        assert exc_info.value.code == 1


class TestE2eExternalBusyCheckout(_RegisteredCheckoutTestCase):
    """A rival run holding this repo+ref checkout must exit the CLI, not traceback.

    Two agents on the same ref is the likeliest outcome of per-ref isolation, and
    ``resolve_external_specs_path`` answers it with ``SpecsCheckoutBusyError``. Unmapped
    at the CLI seam that turns a resolution failure into one ``SystemExit``, that refusal
    reaches the operator as a Django traceback and the run's exit code is Django's, not
    the command's.
    """

    @_patch_overlays(_OVERLAY_REPO_OVERLAY)
    @override_settings(**SETTINGS)
    def test_a_rival_holding_the_ref_exits_1_without_a_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "e2e-specs"
            lock = e2e_specs_mod.lock_path(root, "widget-app", "migration-branch")
            lock.parent.mkdir(parents=True, exist_ok=True)
            # A rival is another PROCESS: a raw descriptor this module's registry does not own.
            rival = os.open(lock, os.O_RDWR | os.O_CREAT, 0o644)
            fcntl.flock(rival, fcntl.LOCK_EX | fcntl.LOCK_NB)
            try:
                with (
                    patch.dict("os.environ", {"T3_TEST_OVERLAY_E2E_URL": str(Path(tmp) / "upstream.git")}),
                    patch.object(e2e_runners_mod, "get_data_dir", return_value=root),
                    pytest.raises(SystemExit) as exc_info,
                ):
                    call_command("e2e", "external")
            finally:
                os.close(rival)

        assert exc_info.value.code == 1


class TestE2eExternal(_ResolvedSpecsDir):
    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_target_dev_without_base_url_raises_system_exit_1(self) -> None:
        """`e2e external --target dev` without BASE_URL is a misconfig — exit 1.

        Regression: the message was written to stderr but the
        command still returned (exit 0).
        """
        with patch.object(e2e_mod.Command, "_resolve_target", return_value="dev"):
            os.environ.pop("BASE_URL", None)
            with pytest.raises(SystemExit) as exc_info:
                call_command("e2e", "external", target="dev")
        assert exc_info.value.code == 1

    @_patch_overlays(_DERIVED_BASE_URL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_target_dev_without_base_url_runs_against_the_overlay_derived_url(self) -> None:
        mock_result = MagicMock(returncode=0)
        with (
            patch.dict("os.environ", {}, clear=False),
            patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
        ):
            os.environ.pop("BASE_URL", None)
            result = cast("str", call_command("e2e", "external", target="dev"))

        assert "passed" in result
        assert mock_run.call_args[1]["env"]["BASE_URL"] == "https://derived.example"

    @_patch_overlays(_DERIVED_BASE_URL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_an_explicit_base_url_beats_the_overlay_derived_one(self) -> None:
        mock_result = MagicMock(returncode=0)
        with (
            patch.dict("os.environ", {"BASE_URL": "https://explicit.example"}, clear=False),
            patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
        ):
            call_command("e2e", "external", target="dev")

        assert mock_run.call_args[1]["env"]["BASE_URL"] == "https://explicit.example"

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_target_qa_with_no_url_from_anywhere_names_the_missing_base_url(self) -> None:
        stderr = StringIO()
        with patch.dict("os.environ", {}, clear=False), patch.object(utils_run_mod, "Popen") as mock_run:
            os.environ.pop("BASE_URL", None)
            with pytest.raises(SystemExit) as exc_info:
                call_command("e2e", "external", target="qa", stderr=stderr)

        assert exc_info.value.code == 1
        assert "--target qa requires BASE_URL" in stderr.getvalue()
        mock_run.assert_not_called()

    @_patch_overlays(_EXTERNAL_RUNNER_OVERLAY)
    @override_settings(**SETTINGS)
    def test_stack_target_uses_host_published_overlay_port_and_local_spec_mode(self) -> None:
        mock_result = MagicMock(returncode=0)
        with (
            patch.dict(
                "os.environ",
                {
                    "E2E_TARGET": "dev",
                    "E2E_TENANT": "ambient-remote",
                    "E2E_ACME_PASSWORD": "remote-password",
                    "E2E_SELFSERVICE_USER": "chosen-user",
                },
            ),
            patch.object(_resolvers_mod, "host_published_port_host", return_value="host.docker.internal"),
            patch.object(_resolvers_mod, "resolve_worktree", side_effect=AssertionError("stack resolved a worktree")),
            patch("socket.create_connection"),
            patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
        ):
            result = cast("str", call_command("e2e", "external", target="stack"))

        assert "passed" in result.lower()
        env = mock_run.call_args.kwargs["env"]
        assert env["BASE_URL"] == "http://host.docker.internal:4200"
        assert env["T3_E2E_TARGET"] == "local"
        assert env["E2E_TARGET"] == "local"
        assert "E2E_TENANT" not in env
        assert "E2E_ACME_PASSWORD" not in env
        assert env["E2E_SELFSERVICE_USER"] == "chosen-user"

    @_patch_overlays(_EXTERNAL_RUNNER_OVERLAY)
    @override_settings(**SETTINGS)
    def test_stack_target_refuses_an_unreachable_port_with_the_start_remedy(self) -> None:
        stderr = StringIO()
        with (
            patch.object(_resolvers_mod, "host_published_port_host", return_value="host.docker.internal"),
            patch("socket.create_connection", side_effect=OSError("connection refused")),
            pytest.raises(SystemExit) as exc_info,
        ):
            call_command("e2e", "external", target="stack", stderr=stderr)

        assert exc_info.value.code == 1
        assert "http://host.docker.internal:4200" in stderr.getvalue()
        assert "t3 test tool stack up" in stderr.getvalue()

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_runs_external_tests_with_variant(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt_dir = tmp_path / "worktree"
            wt_dir.mkdir()
            # The env cache lives out-of-repo under the ticket dir's .t3-cache/
            # sibling, per repo, never inside the repo working tree
            cache_dir = wt_dir.parent / ".t3-cache" / wt_dir.name
            cache_dir.mkdir(parents=True, exist_ok=True)
            (cache_dir / ".t3-env.cache").write_text(f"WT_VARIANT=acme\nTICKET_DIR={tmp_path}\n", encoding="utf-8")

            ticket = Ticket.objects.create(
                overlay="test",
                issue_url="https://example.com/issues/variant",
                variant="acme",
            )
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
                state=Worktree.State.SERVICES_UP,
            )
            mock_result = MagicMock(returncode=0)
            with (
                patch.dict("os.environ", {"T3_ORIG_CWD": str(wt_dir)}),
                patch.object(e2e_disc_mod, "get_service_port", return_value=5555),
                patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
            ):
                result = cast("str", call_command("e2e", "external"))
            assert "passed" in result
            env = mock_run.call_args[1]["env"]
            assert env["BASE_URL"] == "http://localhost:5555"
            assert env["E2E_TENANT"] == "acme"
            assert env["CI"] == "1"

    @_patch_overlays(_PLAYWRIGHT_ARGS_OVERLAY)
    @override_settings(**SETTINGS)
    def test_overlay_playwright_args_select_config_per_spec(self) -> None:
        """An overlay maps a spec lane to its Playwright config (``-c <config>``).

        A multi-config Playwright suite needs the right ``-c`` per lane; the
        overlay knows the lane->config mapping. The external runner must thread
        ``e2e.playwright_args(spec)`` into the ``npx playwright test``
        command — without it, an api spec runs under the wrong default
        config (the UI-login one) and fails.
        """
        spec = "specs/api/acme.spec.ts"
        with self._external_run(spec) as mock_run:
            cmd = mock_run.call_args[0][0]
        assert cmd[:3] == ["npx", "playwright", "test"]
        assert "-c" in cmd
        assert cmd[cmd.index("-c") + 1] == "api.config.ts"
        assert spec in cmd

    @_patch_overlays(_PLAYWRIGHT_ARGS_OVERLAY)
    @override_settings(**SETTINGS)
    def test_overlay_playwright_args_empty_for_other_lanes(self) -> None:
        """A spec the overlay does not map adds no Playwright args (default-empty)."""
        spec = "specs/acme/widget-order/gift-card.spec.ts"
        with self._external_run(spec) as mock_run:
            cmd = mock_run.call_args[0][0]
        assert "-c" not in cmd
        assert spec in cmd

    @_patch_overlays(_PLAYWRIGHT_ARGS_OVERLAY)
    @override_settings(**SETTINGS)
    def test_playwright_args_are_shlex_split_keeping_quoted_values_intact(self) -> None:
        """``--playwright-args`` is shlex-split, so a quoted value stays ONE arg (F3.6).

        ``str.split`` fractured ``--grep "smoke test"`` into ``--grep``, ``"smoke``,
        ``test"`` — three broken tokens Playwright can't parse. ``shlex.split``
        keeps the quoted value as a single argument.
        """
        spec = "specs/acme/widget-order/gift-card.spec.ts"
        with self._external_run(spec, playwright_args='--grep "smoke test"') as mock_run:
            cmd = mock_run.call_args[0][0]
        assert "--grep" in cmd
        assert "smoke test" in cmd
        # The naive split would have produced these fractured tokens.
        assert '"smoke' not in cmd
        assert 'test"' not in cmd

    @_patch_overlays(_PLAYWRIGHT_ARGS_OVERLAY)
    @override_settings(**SETTINGS)
    def test_update_snapshots_never_reads_a_following_spec_path_as_its_mode(self) -> None:
        """Playwright reads an optional mode after a bare ``--update-snapshots``, so the flag carries its mode inline.

        A spec path at the start of ``--playwright-args`` follows the flag and was read as an unknown mode.
        """
        spec = "specs/acme/widget-order/gift-card.spec.ts"
        second_spec = "specs/acme/widget-order/voucher.spec.ts"
        with self._external_run(spec, playwright_args=second_spec, update_snapshots=True) as mock_run:
            cmd = mock_run.call_args[0][0]
        snapshot_flags = [arg for arg in cmd if arg.partition("=")[0] in {"--update-snapshots", "-u"}]
        assert snapshot_flags == ["--update-snapshots=changed"]
        assert second_spec in cmd

    @contextmanager
    def _external_run(
        self, spec: str, *, playwright_args: str = "", update_snapshots: bool = False
    ) -> Generator[MagicMock]:
        """Run ``e2e external <spec> --target local`` against a provisioned worktree.

        Yields the ``Popen`` mock so the caller can assert the built command.
        ``playwright_args`` threads the ``--playwright-args`` flag through.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt_dir = tmp_path / "worktree"
            wt_dir.mkdir()
            ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/pwargs")
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
                state=Worktree.State.SERVICES_UP,
            )
            mock_result = MagicMock(returncode=0)
            with (
                patch.dict("os.environ", {"T3_ORIG_CWD": str(wt_dir)}),
                patch.object(e2e_disc_mod, "get_service_port", return_value=5555),
                patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
            ):
                call_command(
                    "e2e",
                    "external",
                    test_path=spec,
                    target="local",
                    playwright_args=playwright_args,
                    update_snapshots=update_snapshots,
                )
                yield mock_run

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_local_target_exports_compose_project_name(self) -> None:
        """The local target hands the teatree compose project to the spec.

        A spec that resolves the backend via a bare ``docker compose port
        web 8000`` / ``docker compose exec -T web`` (run from the backend
        repo dir, no ``-p``) would otherwise default the project name to
        the directory basename and miss the teatree-managed stack — the one
        whose ``web`` container has the restored-Postgres ``DATABASE_URL``
        injected. Exporting ``COMPOSE_PROJECT_NAME`` (the value
        ``compose_project(worktree)`` returns) makes those bare
        ``docker compose`` calls deterministically target the provisioned
        stack with no spec change.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt_dir = tmp_path / "worktree"
            wt_dir.mkdir()

            ticket = Ticket.objects.create(
                overlay="test",
                issue_url="https://example.com/issues/1151",
            )
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
                state=Worktree.State.SERVICES_UP,
            )
            mock_result = MagicMock(returncode=0)
            with (
                patch.dict("os.environ", {"T3_ORIG_CWD": str(wt_dir)}),
                patch.object(e2e_disc_mod, "get_service_port", return_value=5555),
                patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
            ):
                result = cast("str", call_command("e2e", "external", target="local"))
            assert "passed" in result
            env = mock_run.call_args[1]["env"]
            assert env["COMPOSE_PROJECT_NAME"] == f"backend-wt{ticket.pk}"

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_linked_to_routes_discovery_at_named_ticket(self) -> None:
        """``--linked-to <ticket>`` ties the e2e cache repo's run to a backend ticket.

        An external e2e cache repo's auto-registered worktree can be ticketless or
        belong to a different ticket than the backend stack, so port discovery alone
        finds nothing. The explicit link tells the runner which backend ticket owns the
        stack and the COMPOSE_PROJECT_NAME / env-cache lookup also routes through that
        ticket — so a single command boots the spec against the linked backend without
        manual ``BASE_URL``/``COMPOSE_PROJECT_NAME`` overrides.
        """
        with tempfile.TemporaryDirectory() as tmp:
            captured_env_caches: list[dict[str, str]] = []

            def _e2e_env_extras(self: object, env_cache: dict[str, str], **_kwargs: object) -> dict[str, str]:
                _ = self
                captured_env_caches.append(dict(env_cache))
                return {
                    "E2E_TENANT": env_cache.get("WT_VARIANT", ""),
                    "SPEC_PATH_SEEN": env_cache.get("T3_E2E_TEST_PATH", ""),
                }

            tmp_path = Path(tmp)
            backend_wt_dir = tmp_path / "backend-worktree"
            backend_wt_dir.mkdir()
            # The env cache lives in the linked backend ticket's out-of-repo
            # .t3-cache/ sibling, per repo, never inside the repo working tree
            # — overlay extras (E2E_TENANT, app
            # credentials) are sourced from there.
            cache_dir = backend_wt_dir.parent / ".t3-cache" / backend_wt_dir.name
            cache_dir.mkdir(parents=True, exist_ok=True)
            (cache_dir / ".t3-env.cache").write_text(
                f"WT_VARIANT=tenant-child\nTICKET_DIR={backend_wt_dir.parent}\n",
                encoding="utf-8",
            )
            e2e_cache_dir = tmp_path / "e2e-cache"
            e2e_cache_dir.mkdir()

            # Backend ticket: the stack the user wants to test against.
            backend_ticket = Ticket.objects.create(
                overlay="test",
                issue_url="https://example.com/issues/backend",
                variant="tenant-child",
            )
            Worktree.objects.create(
                overlay="test",
                ticket=backend_ticket,
                repo_path="backend-repo",
                branch="backend",
                extra={"worktree_path": str(backend_wt_dir)},
                state=Worktree.State.SERVICES_UP,
            )

            # E2E cache "worktree": auto-registered, ticketless or different
            # ticket. The user's CWD when calling `e2e external` is the cache.
            e2e_ticket = Ticket.objects.create(
                overlay="test",
                issue_url="auto:e2e-cache",
            )
            Worktree.objects.create(
                overlay="test",
                ticket=e2e_ticket,
                repo_path="e2e-cache-repo",
                branch="e2e",
                extra={"worktree_path": str(e2e_cache_dir)},
            )

            mock_result = MagicMock(returncode=0)
            with (
                patch.dict(
                    "os.environ",
                    {"T3_ORIG_CWD": str(e2e_cache_dir)},
                    clear=False,
                ),
                patch.object(e2e_disc_mod, "get_service_port", return_value=62674),
                patch.object(FullE2E, "env_extras", _e2e_env_extras),
                patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
            ):
                os.environ.pop("BASE_URL", None)
                result = cast(
                    "str",
                    call_command(
                        "e2e",
                        "external",
                        test_path="tests/specs/widget-flow.spec.ts",
                        target="local",
                        linked_to=backend_ticket.pk,
                    ),
                )

            assert "passed" in result
            env = mock_run.call_args[1]["env"]
            assert captured_env_caches == [
                {
                    "WT_VARIANT": "tenant-child",
                    "TICKET_DIR": str(backend_wt_dir.parent),
                    "T3_E2E_TEST_PATH": "tests/specs/widget-flow.spec.ts",
                },
            ]
            # Frontend discovered via the linked backend worktree's project.
            assert env["BASE_URL"] == "http://localhost:62674"
            # COMPOSE_PROJECT_NAME points at the backend worktree's project,
            # not the e2e cache worktree's.
            assert env["COMPOSE_PROJECT_NAME"] == f"backend-repo-wt{backend_ticket.pk}"
            # The env-cache that feeds e2e.env_extras must be
            # the linked backend worktree's, so overlay-derived extras (e.g.
            # E2E_TENANT=<variant>) reach the spec.
            assert env["E2E_TENANT"] == "tenant-child"
            assert env["SPEC_PATH_SEEN"] == "tests/specs/widget-flow.spec.ts"

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_linked_to_resolves_without_cwd_worktree_row(self) -> None:
        """``--linked-to`` succeeds even when cwd has no worktree row.

        Regression for: ``_resolve_target_env`` called
        ``resolve_worktree()`` unconditionally before the link routing, so
        running from a standalone external e2e repo (no ``.t3-cache`` env
        cache, no DB row for the cwd) raised ``WorktreeNotFoundError`` before
        ``--linked-to`` could supply the backend worktree.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            backend_wt_dir = tmp_path / "backend-worktree"
            backend_wt_dir.mkdir()
            # The env cache lives out-of-repo under the ticket dir's .t3-cache/
            # sibling, per repo, never inside the repo working tree
            cache_dir = backend_wt_dir.parent / ".t3-cache" / backend_wt_dir.name
            cache_dir.mkdir(parents=True, exist_ok=True)
            (cache_dir / ".t3-env.cache").write_text(
                f"WT_VARIANT=acme\nTICKET_DIR={backend_wt_dir.parent}\n",
                encoding="utf-8",
            )
            standalone_e2e_dir = tmp_path / "standalone-e2e"
            standalone_e2e_dir.mkdir()

            backend_ticket = Ticket.objects.create(
                overlay="test",
                issue_url="https://example.com/issues/2287",
                variant="acme",
            )
            Worktree.objects.create(
                overlay="test",
                ticket=backend_ticket,
                repo_path="backend-repo",
                branch="backend",
                extra={"worktree_path": str(backend_wt_dir)},
                state=Worktree.State.SERVICES_UP,
            )

            mock_result = MagicMock(returncode=0)
            with (
                patch.dict(
                    "os.environ",
                    {
                        "T3_ORIG_CWD": str(standalone_e2e_dir),
                    },
                    clear=False,
                ),
                patch.object(e2e_disc_mod, "get_service_port", return_value=4202),
                patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
            ):
                os.environ.pop("BASE_URL", None)
                result = cast(
                    "str",
                    call_command("e2e", "external", target="local", linked_to=backend_ticket.pk),
                )

            assert "passed" in result
            env = mock_run.call_args[1]["env"]
            assert env["BASE_URL"] == "http://localhost:4202"
            assert env["COMPOSE_PROJECT_NAME"] == f"backend-repo-wt{backend_ticket.pk}"
            assert env["E2E_TENANT"] == "acme"

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_linked_to_unknown_ticket_exits_with_error(self) -> None:
        """``--linked-to <bogus-pk>`` is a misconfig — fail fast with exit 2.

        Misconfigured link IDs must not silently fall through to the
        resolved-worktree path; that would mask the user's intent.
        """
        with (
            pytest.raises(SystemExit) as exc_info,
        ):
            call_command("e2e", "external", target="local", linked_to=9_999_999)

        assert exc_info.value.code == 2

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_remote_targets_do_not_export_compose_project_name(self) -> None:
        """DEV/QA targets hit deployed envs — no local stack to point at.

        ``COMPOSE_PROJECT_NAME`` must not leak into a dev run (no local
        docker stack exists; a stray value would mis-scope any incidental
        ``docker compose`` call the spec makes on dev).
        """
        for target, base_url in [
            ("dev", "https://dev.example.com"),
            ("qa", "https://qa.example.com"),
        ]:
            with self.subTest(target=target):
                mock_result = MagicMock(returncode=0)
                with (
                    patch.dict(
                        "os.environ",
                        {"BASE_URL": base_url},
                        clear=False,
                    ),
                    patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
                ):
                    os.environ.pop("COMPOSE_PROJECT_NAME", None)
                    result = cast("str", call_command("e2e", "external", target=target))

                assert "passed" in result
                env = mock_run.call_args[1]["env"]
                assert env["BASE_URL"] == base_url
                assert env["T3_E2E_TARGET"] == target
                assert "COMPOSE_PROJECT_NAME" not in env

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_external_run_names_the_evidence_files_the_overlay_collected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt_dir = tmp_path / "worktree"
            wt_dir.mkdir()
            ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/evidence")
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
                state=Worktree.State.SERVICES_UP,
            )
            picture = tmp_path / "evidence" / "login-1.jpg"
            stdout = StringIO()
            with (
                patch.dict("os.environ", {"T3_ORIG_CWD": str(wt_dir)}),
                patch.object(e2e_disc_mod, "get_service_port", return_value=4200),
                patch.object(utils_run_mod, "Popen", _popen_for(MagicMock(returncode=0))),
                patch.object(FullE2E, "prepare_evidence", return_value=MagicMock(return_value=[picture])) as collect,
            ):
                call_command("e2e", "external", stdout=stdout)

            assert f"Evidence file: {picture}" in stdout.getvalue()
            assert collect.call_args.kwargs["context"].artifacts_dir != ""
            collect.return_value.assert_called_once_with(0)

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_external_run_is_headless_with_no_headed_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt_dir = tmp_path / "worktree"
            wt_dir.mkdir()

            ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/headed")
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
                state=Worktree.State.SERVICES_UP,
            )
            mock_result = MagicMock(returncode=1)
            with (
                patch.dict("os.environ", {"T3_ORIG_CWD": str(wt_dir)}),
                patch.object(e2e_disc_mod, "get_service_port", return_value=4200),
                patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
                pytest.raises(SystemExit) as exc_info,
            ):
                call_command("e2e", "external")
            assert exc_info.value.code == 1
            assert "--headed" not in mock_run.call_args[0][0]
            assert mock_run.call_args[1]["env"]["CI"] == "1"

            with pytest.raises(TypeError):
                call_command("e2e", "external", headed=True)

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_custom_test_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt_dir = tmp_path / "worktree"
            wt_dir.mkdir()

            ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/path")
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
                state=Worktree.State.SERVICES_UP,
            )
            mock_result = MagicMock(returncode=0)
            with (
                patch.dict("os.environ", {"T3_ORIG_CWD": str(wt_dir)}),
                patch.object(e2e_disc_mod, "get_service_port", return_value=4200),
                patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
            ):
                call_command("e2e", "external", test_path="tests/login.py")
            cmd = mock_run.call_args[0][0]
            assert "tests/login.py" in cmd

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_frontend_not_running_raises_system_exit_1(self) -> None:
        """A missing local frontend is an unmet precondition — exit 1."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt_dir = tmp_path / "worktree"
            wt_dir.mkdir()

            ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/nofe")
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
                state=Worktree.State.SERVICES_UP,
            )
            with (
                patch.dict("os.environ", {"T3_ORIG_CWD": str(wt_dir)}),
                patch.object(e2e_disc_mod, "get_service_port", return_value=None),
                pytest.raises(SystemExit) as exc_info,
            ):
                call_command("e2e", "external")
            assert exc_info.value.code == 1

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_base_url_env_skips_port_discovery(self) -> None:
        """When BASE_URL is set, port discovery is skipped and BASE_URL is preserved."""
        mock_result = MagicMock(returncode=0)
        with (
            patch.dict(
                "os.environ",
                {"BASE_URL": "https://dev.example.com"},
                clear=False,
            ),
            patch.object(_resolvers_mod, "_discover_frontend_port") as mock_discover,
            patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
        ):
            result = cast("str", call_command("e2e", "external"))

        assert "passed" in result
        mock_discover.assert_not_called()
        env = mock_run.call_args[1]["env"]
        assert env["BASE_URL"] == "https://dev.example.com"

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_base_url_env_with_repo_flag(self) -> None:
        """BASE_URL + --repo: clones repo and skips port discovery."""
        with tempfile.TemporaryDirectory() as tmp:
            playwright_root = Path(tmp) / "clone" / "e2e"
            playwright_root.mkdir(parents=True)

            repo = config_mod.E2ERepo(name="svc", url="git@example.com:org/svc.git", branch="main")
            mock_result = MagicMock(returncode=0)
            with (
                patch.dict("os.environ", {"BASE_URL": "https://dev.example.com"}, clear=False),
                patch.object(e2e_runners_mod, "load_e2e_repos", return_value=[repo]),
                patch.object(e2e_runners_mod, "clone_or_update_e2e_repo", return_value=playwright_root),
                patch.object(_resolvers_mod, "_discover_frontend_port") as mock_discover,
                patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
            ):
                result = cast("str", call_command("e2e", "external", repo="svc"))

        assert "passed" in result
        mock_discover.assert_not_called()
        env = mock_run.call_args[1]["env"]
        assert env["BASE_URL"] == "https://dev.example.com"


class TestE2eExternalRunsFromTheOverlaysSuiteDirectory(_ResolvedSpecsDir):
    """The directory ``overlay.suite_dir`` names is where the run starts, is checked and is collected from."""

    qa_lane = E2eLane(targets=frozenset({"qa"}), deployment_urls={"qa": "https://qa.example.com"})

    @_patch_overlays(FULL_OVERLAY)
    def test_missing_registered_lane_stops_before_playwright(self) -> None:
        spec = "tests/checkout.spec.ts"
        with (
            patch.dict("os.environ", {"BASE_URL": "https://qa.example.com"}),
            patch.object(FullE2E, "spec_paths", return_value=(spec,)),
            patch.object(FullE2E, "run_provenance", return_value="checkout"),
            patch.object(utils_run_mod, "Popen", _popen_for(MagicMock(returncode=0))) as child,
            pytest.raises(SystemExit) as refused,
        ):
            call_command("e2e", "external", test_path=spec, target="qa")
        assert refused.value.code == 2
        child.assert_not_called()

    @_patch_overlays(FULL_OVERLAY)
    def test_capture_records_the_lane_playwright_executed(self) -> None:
        spec = "tests/checkout.spec.ts"
        head = self._spec_checkout(spec)
        lane = replace(self.qa_lane, playwright_args=("-c", "nested.ts"))
        with (
            tempfile.TemporaryDirectory() as artifacts,
            patch.dict("os.environ", {"BASE_URL": ""}),
            patch.object(FullE2E, "spec_paths", return_value=(spec,)),
            patch.object(FullE2E, "run_provenance", return_value="checkout"),
            patch.object(FullE2E, "e2e_lanes", return_value={"checkout": lane}),
            patch.object(utils_run_mod, "Popen") as child,
        ):

            def executed_spec(args: list[str], *, env: dict[str, str], **kwargs: object) -> object:
                assert env["BASE_URL"] == "https://qa.example.com"
                assert env["T3_PLAYWRIGHT_EXPECTED_SPEC"] == str(self.specs_dir.resolve() / spec)
                Path(env["T3_PLAYWRIGHT_COUNTS_FILE"]).write_text('{"passed": 1, "spec_passed": 1}', encoding="utf-8")
                return _popen_for(MagicMock(returncode=0))(args, env=env, **kwargs)

            child.side_effect = executed_spec
            call_command("e2e", "external", test_path=spec, target="qa", artifacts_dir=artifacts)
            command = child.call_args.args[0]
            assert "nested.ts" in command
            assert "--update-snapshots=none" in command
            assert re.fullmatch(command[3], str(self.specs_dir.resolve() / spec))
            assert not re.fullmatch(command[3], str(self.specs_dir.resolve() / "nested" / spec))
            receipts = list(Path(artifacts).rglob("*.evidence.json"))
            assert len(receipts) == 1
            facts = json.loads(receipts[0].read_text())
            assert facts["repo"] == "gitlab.com/example/e2e"
            assert facts["head_sha"] == head
            assert (facts["lane"], facts["specs"], facts["result"], facts["target"]) == (
                "checkout",
                [spec],
                "green",
                "qa",
            )

    @_patch_overlays(FULL_OVERLAY)
    def test_passing_against_a_different_endpoint_earns_no_qa_receipt(self) -> None:
        spec = "tests/checkout.spec.ts"
        self._spec_checkout(spec)

        with (
            tempfile.TemporaryDirectory() as artifacts,
            patch.dict("os.environ", {"BASE_URL": "https://dev.example.com"}),
            patch.object(FullE2E, "spec_paths", return_value=(spec,)),
            patch.object(FullE2E, "run_provenance", return_value="checkout"),
            patch.object(FullE2E, "e2e_lanes", return_value={"checkout": self.qa_lane}),
            patch.object(utils_run_mod, "Popen") as child,
        ):

            def passing(args: list[str], *, env: dict[str, str], **kwargs: object) -> object:
                assert env["BASE_URL"] == "https://dev.example.com"
                if counts := env.get("T3_PLAYWRIGHT_COUNTS_FILE"):
                    Path(counts).write_text('{"passed": 1, "spec_passed": 1}', encoding="utf-8")
                return _popen_for(MagicMock(returncode=0))(args, env=env, **kwargs)

            child.side_effect = passing
            assert (
                call_command("e2e", "external", test_path=spec, target="qa", artifacts_dir=artifacts) == "E2E passed."
            )
            assert not list(Path(artifacts).rglob("lane.evidence.json"))

    @_patch_overlays(FULL_OVERLAY)
    def test_a_config_failure_leaves_the_same_head_free_to_record_a_passing_run(self) -> None:
        spec = "tests/checkout.spec.ts"
        head = self._spec_checkout(spec)

        with (
            tempfile.TemporaryDirectory() as artifacts,
            patch.dict("os.environ", {"BASE_URL": "https://qa.example.com"}),
            patch.object(FullE2E, "spec_paths", return_value=(spec,)),
            patch.object(FullE2E, "run_provenance", return_value="checkout"),
            patch.object(FullE2E, "e2e_lanes", return_value={"checkout": self.qa_lane}),
            patch.object(utils_run_mod, "Popen", _popen_for(MagicMock(returncode=1))) as child,
        ):
            with pytest.raises(SystemExit) as failure:
                call_command("e2e", "external", test_path=spec, target="qa", artifacts_dir=artifacts)
            assert failure.value.code == 1

            def passing(args: list[str], *, env: dict[str, str], **kwargs: object) -> object:
                Path(env["T3_PLAYWRIGHT_COUNTS_FILE"]).write_text('{"passed": 1, "spec_passed": 1}', encoding="utf-8")
                return _popen_for(MagicMock(returncode=0))(args, env=env, **kwargs)

            child.side_effect = passing
            call_command("e2e", "external", test_path=spec, target="qa", artifacts_dir=artifacts)
            facts = [json.loads(path.read_text()) for path in Path(artifacts).rglob("lane.evidence.json")]
            assert [(receipt["head_sha"], receipt["result"]) for receipt in facts] == [(head, "green")]

    def _spec_checkout(self, spec: str) -> str:
        _git(self.specs_dir, "init", "-q", "-b", "main")
        _git(self.specs_dir, "remote", "add", "origin", "https://gitlab.com/example/e2e.git")
        path = self.specs_dir / spec
        path.parent.mkdir(parents=True)
        path.write_text("committed spec")
        _git(self.specs_dir, "add", "--", spec)
        _git(self.specs_dir, "-c", "user.email=t@example.com", "-c", "user.name=Test", "commit", "-qm", "spec")
        return subprocess.check_output([_GIT, "-C", str(self.specs_dir), "rev-parse", "HEAD"], text=True).strip()

    @_patch_overlays(FULL_OVERLAY)
    def test_a_passing_setup_project_cannot_attest_an_unexecuted_spec(self) -> None:
        spec = "tests/checkout.spec.ts"
        self._spec_checkout(spec)
        with (
            tempfile.TemporaryDirectory() as artifacts,
            patch.dict("os.environ", {"BASE_URL": "https://qa.example.com"}),
            patch.object(FullE2E, "spec_paths", return_value=(spec,)),
            patch.object(FullE2E, "run_provenance", return_value="checkout"),
            patch.object(FullE2E, "e2e_lanes", return_value={"checkout": self.qa_lane}),
            patch.object(utils_run_mod, "Popen") as child,
        ):

            def setup_project(args: list[str], *, env: dict[str, str], **kwargs: object) -> object:
                Path(env["T3_PLAYWRIGHT_COUNTS_FILE"]).write_text('{"passed": 1}', encoding="utf-8")
                return _popen_for(MagicMock(returncode=0))(args, env=env, **kwargs)

            child.side_effect = setup_project
            error = StringIO()
            with pytest.raises(SystemExit) as failure:
                call_command("e2e", "external", test_path=spec, target="qa", artifacts_dir=artifacts, stderr=error)
            assert failure.value.code == 1
            assert "no passing tests from the registered spec" in error.getvalue()
            assert not list(Path(artifacts).rglob("lane.evidence.json"))

    @_patch_overlays(FULL_OVERLAY)
    def test_a_run_on_uncommitted_spec_content_cannot_attest_the_head(self) -> None:
        spec = "tests/checkout.spec.ts"
        self._spec_checkout(spec)
        (self.specs_dir / spec).write_text("different spec")
        with (
            tempfile.TemporaryDirectory() as artifacts,
            patch.dict("os.environ", {"BASE_URL": "https://qa.example.com"}),
            patch.object(FullE2E, "spec_paths", return_value=(spec,)),
            patch.object(FullE2E, "run_provenance", return_value="checkout"),
            patch.object(FullE2E, "e2e_lanes", return_value={"checkout": self.qa_lane}),
            patch.object(utils_run_mod, "Popen", _popen_for(MagicMock(returncode=0))),
        ):
            assert (
                call_command("e2e", "external", test_path=spec, target="qa", artifacts_dir=artifacts) == "E2E passed."
            )
            assert not list(Path(artifacts).rglob("lane.evidence.json"))

    @_patch_overlays(FULL_OVERLAY)
    def test_a_snapshot_mismatch_cannot_issue_green_evidence_even_when_updated(self) -> None:
        spec = "tests/checkout.spec.ts"
        self._spec_checkout(spec)
        baseline = self.specs_dir / "baseline.txt"
        baseline.write_text("before")
        _git(self.specs_dir, "add", "--", baseline.name)
        _git(self.specs_dir, "-c", "user.email=t@example.com", "-c", "user.name=Test", "commit", "-qm", "baseline")
        with (
            tempfile.TemporaryDirectory() as artifacts,
            patch.dict("os.environ", {"BASE_URL": "https://qa.example.com"}),
            patch.object(FullE2E, "spec_paths", return_value=(spec,)),
            patch.object(FullE2E, "run_provenance", return_value="checkout"),
            patch.object(FullE2E, "e2e_lanes", return_value={"checkout": self.qa_lane}),
            patch.object(utils_run_mod, "Popen") as child,
        ):

            def mismatch(args: list[str], *, env: dict[str, str], **kwargs: object) -> object:
                if "--update-snapshots=changed" in args:
                    baseline.write_text("after")
                status = int(baseline.read_text() != "after")
                if status:
                    Path(env["T3_PLAYWRIGHT_COUNTS_FILE"]).write_text(
                        '{"failed": 1, "spec_failed": 1}', encoding="utf-8"
                    )
                return _popen_for(MagicMock(returncode=status))(args, env=env, **kwargs)

            child.side_effect = mismatch
            with pytest.raises(SystemExit) as failure:
                call_command("e2e", "external", test_path=spec, target="qa", artifacts_dir=artifacts)
            assert failure.value.code == 1
            assert baseline.read_text() == "before"
            call_command("e2e", "external", test_path=spec, target="qa", artifacts_dir=artifacts, update_snapshots=True)
            assert baseline.read_text() == "after"
            facts = [json.loads(path.read_text()) for path in Path(artifacts).rglob("*.evidence.json")]
            assert [receipt["result"] for receipt in facts] == ["red"]

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_playwright_the_preflight_and_the_evidence_all_use_the_suite_directory(self) -> None:
        suite = self.specs_dir / "own-suite"
        preflight_seen: list[Path | None] = []

        def _record(_overlay: object, *, specs_path: Path | None, **_kwargs: object) -> list[Callable[[], None]]:
            preflight_seen.append(specs_path)
            return []

        with (
            patch.dict("os.environ", {"BASE_URL": "https://dev.example.com"}, clear=False),
            patch.object(FullE2E, "suite_dir", new=lambda _self, _spec: "own-suite"),
            patch.object(FullE2E, "e2e_preflight", new=_record),
            patch.object(FullE2E, "prepare_evidence", return_value=MagicMock(return_value=[])) as collect,
            patch.object(_resolvers_mod, "_discover_frontend_port"),
            patch.object(utils_run_mod, "Popen", _popen_for(MagicMock(returncode=0))) as popen,
        ):
            call_command("e2e", "external", test_path="own-suite/tests/a.spec.ts")

        assert Path(popen.call_args.kwargs["cwd"]) == suite
        assert preflight_seen == [suite]
        assert collect.call_args.kwargs["suite_path"] == suite
        assert collect.call_args.kwargs["specs_path"] == self.specs_dir


class TestE2eExternalPreflight(_ResolvedSpecsDir):
    """``e2e external`` invokes ``overlay.e2e_preflight()`` before launching Playwright."""

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_passes_customer_base_url_and_the_specs_checkout_then_runs_playwright(self) -> None:
        recorded: list[dict[str, str | Path | None]] = []

        def _record(
            self_overlay: object, *, customer: str | None, base_url: str | None, specs_path: Path | None
        ) -> list[Callable[[], None]]:
            _ = self_overlay
            recorded.append({"customer": customer, "base_url": base_url, "specs_path": specs_path})
            return [lambda: None]

        mock_result = MagicMock(returncode=0)
        with (
            patch.dict(
                "os.environ",
                {
                    "BASE_URL": "https://dev.example.com",
                    "E2E_TENANT": "acme",
                },
                clear=False,
            ),
            patch.object(FullE2E, "e2e_preflight", new=_record),
            patch.object(_resolvers_mod, "_discover_frontend_port"),
            patch.object(utils_run_mod, "Popen", _popen_for(mock_result)),
        ):
            result = cast("str", call_command("e2e", "external"))

        assert "passed" in result
        assert recorded == [{"customer": "acme", "base_url": "https://dev.example.com", "specs_path": self.specs_dir}]

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_failing_check_aborts_before_playwright(self) -> None:
        def _failing(
            self_overlay: object, *, customer: str | None, base_url: str | None, specs_path: Path | None
        ) -> list[Callable[[], None]]:
            _ = self_overlay, customer, base_url, specs_path

            def _fail() -> None:
                msg = "Vendor SSO rejected stored credentials"
                raise RuntimeError(msg)

            return [_fail]

        mock_result = MagicMock(returncode=0)
        with (
            patch.dict(
                "os.environ",
                {
                    "BASE_URL": "https://dev.example.com",
                },
                clear=False,
            ),
            patch.object(FullE2E, "e2e_preflight", new=_failing),
            patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
            patch.object(_resolvers_mod, "_discover_frontend_port"),
            pytest.raises(SystemExit) as exc_info,
        ):
            call_command("e2e", "external")

        assert exc_info.value.code != 0
        mock_run.assert_not_called()


class TestE2eExternalServedLocalFrontend(_ResolvedSpecsDir):
    """``--target local`` runs against a frontend the overlay serves, and refuses when the overlay cannot serve one."""

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_an_overlay_served_frontend_replaces_the_docker_stack_discovery(self) -> None:
        mock_result = MagicMock(returncode=0)
        with (
            patch.object(
                FullE2E, "serve_local_frontend", new=lambda _self, _worktree: ServedFrontend("http://127.0.0.1:5555")
            ),
            patch.object(_resolvers_mod, "resolve_worktree", return_value=None),
            patch.object(_resolvers_mod, "_discover_frontend_port") as discover,
            patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
        ):
            call_command("e2e", "external", target="local")

        assert mock_run.call_args[1]["env"]["BASE_URL"] == "http://127.0.0.1:5555"
        assert mock_run.call_args[1]["env"]["T3_E2E_TARGET"] == "local"
        discover.assert_not_called()

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_a_frontend_served_against_a_deployed_backend_runs_its_specs_in_that_mode_from_the_checkout(self) -> None:
        checkout_specs = self.specs_dir.parent / "checkout" / "e2e"
        checkout_specs.mkdir(parents=True)
        served = ServedFrontend("http://localhost:5555", spec_target="dev", specs_dir=str(checkout_specs))
        with (
            patch.object(FullE2E, "serve_local_frontend", new=lambda _self, _worktree: served),
            patch.object(_resolvers_mod, "resolve_worktree", return_value=None),
            patch.object(e2e_runners_mod, "resolve_external_specs_path") as clone,
            patch.object(utils_run_mod, "Popen", _popen_for(MagicMock(returncode=0))) as mock_run,
        ):
            call_command("e2e", "external", target="local")

        env = mock_run.call_args[1]["env"]
        assert (env["BASE_URL"], env["T3_E2E_TARGET"], env["E2E_TARGET"]) == ("http://localhost:5555", "dev", "dev")
        assert Path(mock_run.call_args[1]["cwd"]) == checkout_specs
        clone.assert_not_called()

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_an_overlay_that_cannot_serve_one_refuses_the_run_with_its_reason(self) -> None:
        def cannot(_self: object, _worktree: object) -> str:
            msg = "no pipeline ran at abc"
            raise RuntimeError(msg)

        stderr = StringIO()
        with (
            patch.object(FullE2E, "serve_local_frontend", new=cannot),
            patch.object(_resolvers_mod, "resolve_worktree", return_value=None),
            patch.object(utils_run_mod, "Popen", _popen_for(MagicMock(returncode=0))) as mock_run,
            pytest.raises(SystemExit) as exc_info,
        ):
            call_command("e2e", "external", target="local", stderr=stderr)

        assert exc_info.value.code == 1
        assert "no pipeline ran at abc" in stderr.getvalue()
        mock_run.assert_not_called()


class TestE2eExternalRunsTheCheckoutsOwnSpecs(_ResolvedSpecsDir):
    """Whatever the target, the specs under test are the checkout's own when the overlay names that directory."""

    def _run(
        self, checkout_specs: str | None, *, no_worktree: bool = False, **options: str
    ) -> tuple[MagicMock, MagicMock]:
        worktree = patch.object(
            e2e_mod, "resolve_worktree", side_effect=WorktreeNotFoundError("none") if no_worktree else None
        )
        with (
            patch.dict(os.environ, {"BASE_URL": "https://dev.example"}),
            patch.object(FullE2E, "checkout_specs_dir", new=lambda _self, _worktree: checkout_specs),
            worktree,
            patch.object(
                e2e_runners_mod, "resolve_external_specs_path", return_value=nullcontext(self.specs_dir)
            ) as clone,
            patch.object(utils_run_mod, "Popen", _popen_for(MagicMock(returncode=0))) as mock_run,
        ):
            call_command("e2e", "external", target="dev", **options)
        return clone, mock_run

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_a_deployed_target_runs_the_specs_of_the_checkout_and_clones_nothing(self) -> None:
        checkout_specs = self.specs_dir.parent / "checkout" / "e2e"
        checkout_specs.mkdir(parents=True)

        clone, mock_run = self._run(str(checkout_specs))

        assert Path(mock_run.call_args[1]["cwd"]) == checkout_specs
        clone.assert_not_called()

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_a_checkout_with_no_specs_directory_falls_back_to_the_declared_specs_repo(self) -> None:
        clone, mock_run = self._run(None)

        assert Path(mock_run.call_args[1]["cwd"]) == self.specs_dir
        clone.assert_called_once()

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_a_run_outside_any_worktree_falls_back_to_the_declared_specs_repo(self) -> None:
        clone, _ = self._run("/checkout/e2e", no_worktree=True)

        clone.assert_called_once()

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_the_checkout_is_looked_up_without_registering_or_re_pointing_a_worktree(self) -> None:
        with (
            patch.dict(os.environ, {"BASE_URL": "https://dev.example"}),
            patch.object(e2e_mod, "resolve_worktree", side_effect=WorktreeNotFoundError("none")) as resolve,
            patch.object(e2e_runners_mod, "resolve_external_specs_path", return_value=nullcontext(self.specs_dir)),
            patch.object(utils_run_mod, "Popen", _popen_for(MagicMock(returncode=0))),
        ):
            call_command("e2e", "external", target="dev")

        resolve.assert_called_once_with(read_only=True)

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_a_worktree_the_lookup_refuses_falls_back_to_the_declared_specs_repo(self) -> None:
        for error in (TicketIdentityCollisionError, WorktreePathConflictError, WorkspaceOwnerCollisionError):
            with (
                self.subTest(error=error.__name__),
                patch.dict(os.environ, {"BASE_URL": "https://dev.example"}),
                patch.object(e2e_mod, "resolve_worktree", side_effect=error("refused")),
                patch.object(
                    e2e_runners_mod, "resolve_external_specs_path", return_value=nullcontext(self.specs_dir)
                ) as clone,
                patch.object(utils_run_mod, "Popen", _popen_for(MagicMock(returncode=0))) as mock_run,
            ):
                call_command("e2e", "external", target="dev")

                assert Path(mock_run.call_args[1]["cwd"]) == self.specs_dir
                clone.assert_called_once()

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_an_explicit_branch_names_another_source_and_the_checkout_is_not_used(self) -> None:
        clone, mock_run = self._run("/checkout/e2e", branch="other-branch")

        assert Path(mock_run.call_args[1]["cwd"]) == self.specs_dir
        clone.assert_called_once()


class TestE2eRun(_ResolvedSpecsDir):
    """`t3 <overlay> e2e run` dispatches to project/external based on overlay config."""

    @_patch_overlays(_PROJECT_RUNNER_OVERLAY)
    @override_settings(**SETTINGS)
    def test_runner_project_invokes_pytest(self) -> None:
        mock_result = MagicMock(returncode=0)
        with (
            patch.object(_resolvers_mod, "resolve_worktree", return_value=None),
            patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
        ):
            result = cast("str", call_command("e2e", "run", docker=False))

        assert "passed" in result
        cmd = mock_run.call_args[0][0]
        assert "pytest" in cmd

    @_patch_overlays(_EXTERNAL_RUNNER_OVERLAY)
    @override_settings(**SETTINGS)
    def test_runner_external_invokes_playwright(self) -> None:
        with (
            patch.dict("os.environ", {"BASE_URL": "https://dev.example"}, clear=False),
        ):
            mock_result = MagicMock(returncode=0)
            with patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run:
                result = cast("str", call_command("e2e", "run"))

            assert "passed" in result
            cmd = mock_run.call_args[0][0]
            assert "playwright" in cmd

    @_patch_overlays(_INFER_PROJECT_OVERLAY)
    @override_settings(**SETTINGS)
    def test_runner_inferred_from_test_dir(self) -> None:
        mock_result = MagicMock(returncode=0)
        with (
            patch.object(_resolvers_mod, "resolve_worktree", return_value=None),
            patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
        ):
            call_command("e2e", "run", docker=False)
        assert "pytest" in mock_run.call_args[0][0]

    @_patch_overlays(_INFER_EXTERNAL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_runner_inferred_from_project_path(self) -> None:
        with (
            patch.dict("os.environ", {"BASE_URL": "https://dev.example"}, clear=False),
        ):
            mock_result = MagicMock(returncode=0)
            with patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run:
                call_command("e2e", "run")
            assert "playwright" in mock_run.call_args[0][0]

    @_patch_overlays(_UNCONFIGURED_OVERLAY)
    @override_settings(**SETTINGS)
    def test_missing_config_exits_with_error(self) -> None:
        with pytest.raises(SystemExit) as exc_info:
            call_command("e2e", "run")
        assert exc_info.value.code == 2

    @_patch_overlays(_EXTERNAL_RUNNER_OVERLAY)
    @override_settings(**SETTINGS)
    def test_run_threads_branch_to_external_runner(self) -> None:
        """``e2e run --branch`` forwards the ref through ``_dispatch_runner`` to ``external``."""
        with patch.object(e2e_mod._external, "run_external", return_value="E2E passed.") as mock_external:
            call_command("e2e", "run", branch="mr/working-branch")
        assert mock_external.call_args.args[1].branch == "mr/working-branch"


class TestLocalBaseUrlNamesTheHost(TestCase):
    """``--target local`` must name the machine that PUBLISHED the frontend port.

    Hard-coding ``localhost`` is correct only when the CLI runs natively. Inside the
    containerized CLI it is the container's own loopback, so global-setup gets
    ECONNREFUSED against a port that is open on the host. Both branches of
    ``_resolve_target_env`` -- linked (``--linked-to``) and cwd-resolved -- build that
    URL, so both are checked.
    """

    def _frontend_url(self, *, host: str, linked: bool, port: int = 62674) -> str | None:
        command = e2e_mod.Command()
        ticket = MagicMock() if linked else None
        with (
            patch.object(_resolvers_mod, "host_published_port_host", return_value=host),
            patch.object(e2e_mod.Command, "_require_frontend_port", return_value=port),
            patch.object(_resolvers_mod, "_resolve_linked_worktree", return_value=MagicMock()),
            patch.object(_resolvers_mod, "_linked_env_cache", return_value=None),
            patch.object(_resolvers_mod, "resolve_worktree", return_value=MagicMock()),
            patch.object(_resolvers_mod, "compose_project", return_value="proj"),
        ):
            return command._resolve_target_env("local", ticket).frontend_url

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_a_native_run_still_says_localhost(self) -> None:
        assert self._frontend_url(host="localhost", linked=False) == "http://localhost:62674"
        assert self._frontend_url(host="localhost", linked=True) == "http://localhost:62674"

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_a_containerized_run_names_the_docker_host(self) -> None:
        expected = "http://host.docker.internal:62674"
        assert self._frontend_url(host="host.docker.internal", linked=False) == expected
        assert self._frontend_url(host="host.docker.internal", linked=True) == expected

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_a_container_that_serves_the_page_itself_opens_its_own_loopback(self) -> None:
        with socket.create_server(("127.0.0.1", 0)) as page:
            port = page.getsockname()[1]
            for linked in (False, True):
                found = self._frontend_url(host="172.17.0.1", linked=linked, port=port)
                assert found == f"http://127.0.0.1:{port}"


class TestTheRunBanner:
    def test_it_names_the_checkout_the_target_and_the_url(self) -> None:
        banner = _resolvers_mod.run_banner(Path("/specs"), "dev", {"BASE_URL": "https://dev.example"})
        assert banner.splitlines() == ["  Running from: /specs", "  Target: dev", "  BASE_URL: https://dev.example"]

    def test_it_names_the_tenant_only_when_one_is_set(self) -> None:
        banner = _resolvers_mod.run_banner(
            Path("/specs"), "qa", {"BASE_URL": "https://qa.example", "E2E_TENANT": "acme"}
        )
        assert banner.splitlines()[-1] == "  E2E_TENANT: acme"


# ── _clone_or_update_e2e_repo ─────────────────────────────────────────


class TestCloneOrUpdateE2eRepo(TestCase):
    def _make_repo(self, *, e2e_dir: str = "e2e") -> "config_mod.E2ERepo":
        return config_mod.E2ERepo(
            name="demo-svc",
            url="git@example.com:org/svc.git",
            branch="feature/e2e",
            e2e_dir=e2e_dir,
        )

    def test_clone_when_not_exists(self) -> None:
        """Calls git clone when cache directory does not exist."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cache_path = e2e_specs_mod.checkout_path(tmp_path / "e2e-repos", "demo-svc", "feature/e2e")

            with (
                patch.object(e2e_runners_mod, "get_data_dir", return_value=tmp_path / "e2e-repos"),
                patch.object(utils_run_mod.subprocess, "run", return_value=MagicMock(returncode=0)) as mock_run,
            ):
                e2e_runners_mod.clone_or_update_e2e_repo(self._make_repo())

            call_args = mock_run.call_args[0][0]
            assert "clone" in call_args
            assert "feature/e2e" in call_args
            assert str(cache_path) in call_args

    def test_fetch_reset_when_exists(self) -> None:
        """Calls git fetch + reset when cache directory already exists."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            cache_path = e2e_specs_mod.checkout_path(tmp_path / "e2e-repos", "demo-svc", "feature/e2e")
            cache_path.mkdir(parents=True)

            calls: list[list[str]] = []

            def capture_run(cmd: list[str], **_kwargs: object) -> MagicMock:
                calls.append(cmd)
                return MagicMock(returncode=0)

            with (
                patch.object(e2e_runners_mod, "get_data_dir", return_value=tmp_path / "e2e-repos"),
                patch.object(utils_run_mod.subprocess, "run", side_effect=capture_run),
            ):
                e2e_runners_mod.clone_or_update_e2e_repo(self._make_repo())

            assert any("fetch" in cmd for cmd in calls)
            assert any("reset" in cmd for cmd in calls)

    def test_returns_playwright_root(self) -> None:
        """Returns cache_path / e2e_dir as the playwright working directory."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            e2e_specs_mod.checkout_path(tmp_path / "e2e-repos", "demo-svc", "feature/e2e").mkdir(parents=True)

            with (
                patch.object(e2e_runners_mod, "get_data_dir", return_value=tmp_path / "e2e-repos"),
                patch.object(utils_run_mod.subprocess, "run", return_value=MagicMock(returncode=0)),
            ):
                result = e2e_runners_mod.clone_or_update_e2e_repo(self._make_repo(e2e_dir="playwright"))

            assert (
                result == e2e_specs_mod.checkout_path(tmp_path / "e2e-repos", "demo-svc", "feature/e2e") / "playwright"
            )

    def test_default_ref_is_repo_branch(self) -> None:
        """With no override, the cloned ref is ``repo.branch``."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with (
                patch.object(e2e_runners_mod, "get_data_dir", return_value=tmp_path / "e2e-repos"),
                patch.object(utils_run_mod.subprocess, "run", return_value=MagicMock(returncode=0)) as mock_run,
            ):
                e2e_runners_mod.clone_or_update_e2e_repo(self._make_repo())
            call_args = mock_run.call_args[0][0]
            assert "feature/e2e" in call_args

    def test_branch_override_replaces_repo_branch(self) -> None:
        """``branch_override`` checks out a real working branch, not ``repo.branch``."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            upstream = _make_upstream_with_branches(tmp_path, ("feature/e2e", "mr/working-branch"))

            repo = config_mod.E2ERepo(name="demo-svc", url=str(upstream), branch="feature/e2e")
            with patch.object(e2e_runners_mod, "get_data_dir", return_value=tmp_path / "e2e-repos"):
                root = e2e_runners_mod.clone_or_update_e2e_repo(repo, "mr/working-branch")

            head = subprocess.run(
                [_GIT, "-C", str(root.parent), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            assert head == "mr/working-branch"

    def test_missing_branch_raises_branch_not_found(self) -> None:
        """A ref absent from the remote raises ``E2eBranchNotFoundError`` (clear message)."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            upstream = _make_upstream_with_branches(tmp_path, ("feature/e2e",))

            repo = config_mod.E2ERepo(name="demo-svc", url=str(upstream), branch="feature/e2e")
            with (
                patch.object(e2e_runners_mod, "get_data_dir", return_value=tmp_path / "e2e-repos"),
                pytest.raises(e2e_runners_mod.E2eBranchNotFoundError) as exc_info,
            ):
                e2e_runners_mod.clone_or_update_e2e_repo(repo, "no-such-branch")
            assert "no-such-branch" in str(exc_info.value)

    def _clone_cmd_for(self, *, url: str, ssh_on_path: str | None, ssh_identity: bool = False) -> list[str]:
        """The git argv ``_clone_or_update_e2e_repo`` builds for *url* on such a host.

        *ssh_identity* provisions a real ``~/.ssh`` private key under a temporary
        ``HOME``, so the identity probe reads a filesystem rather than a patched
        predicate — the venue this fix is about differs from a laptop precisely by
        that directory being absent.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            home = home_under(tmp_path)
            if ssh_identity:
                (home / ".ssh").mkdir(parents=True)
                (home / ".ssh" / "id_ed25519").write_text("key\n")
            repo = config_mod.E2ERepo(name="demo-svc", url=url, branch="feature/e2e")
            with (
                patch.object(e2e_runners_mod, "get_data_dir", return_value=tmp_path / "e2e-repos"),
                patch.object(shutil, "which", return_value=ssh_on_path),
                patch.dict(os.environ, {"HOME": str(home)}, clear=False),
                patch.object(utils_run_mod.subprocess, "run", return_value=MagicMock(returncode=0)) as mock_run,
            ):
                os.environ.pop("SSH_AUTH_SOCK", None)
                e2e_runners_mod.clone_or_update_e2e_repo(repo)
            return list(mock_run.call_args[0][0])

    def test_ssh_url_resolves_to_https_when_the_host_has_no_ssh_client(self) -> None:
        """No ssh client at all, but a baked HTTPS credential helper — so use HTTPS."""
        cmd = self._clone_cmd_for(url="git@gitlab.com:org/svc.git", ssh_on_path=None)

        assert "https://gitlab.com/org/svc.git" in cmd
        assert "git@gitlab.com:org/svc.git" not in cmd

    def test_ssh_url_resolves_to_https_when_a_client_exists_but_no_identity_does(self) -> None:
        """The container venue: ``/usr/bin/ssh`` is present and ``~/.ssh`` does not exist.

        A binary-only predicate keeps a remote git can never authenticate, and the
        resulting failure is indistinguishable from a missing branch.
        """
        cmd = self._clone_cmd_for(url="git@gitlab.com:org/svc.git", ssh_on_path="/usr/bin/ssh")

        assert "https://gitlab.com/org/svc.git" in cmd
        assert "git@gitlab.com:org/svc.git" not in cmd

    def test_explicit_ssh_scheme_resolves_to_https_on_a_keyless_host(self) -> None:
        """``ssh://git@host/path`` is the same remote in the other spelling."""
        cmd = self._clone_cmd_for(url="ssh://git@gitlab.com/org/svc.git", ssh_on_path="/usr/bin/ssh")

        assert "https://gitlab.com/org/svc.git" in cmd

    def test_ssh_url_is_untouched_when_the_host_holds_an_identity(self) -> None:
        """A developer laptop and CI keep the configured remote exactly as before."""
        cmd = self._clone_cmd_for(url="git@gitlab.com:org/svc.git", ssh_on_path="/usr/bin/ssh", ssh_identity=True)

        assert "git@gitlab.com:org/svc.git" in cmd

    def test_https_url_is_untouched_with_or_without_an_ssh_client(self) -> None:
        """Only an ssh form is rewritten; an HTTPS remote is already reachable."""
        for ssh_on_path in (None, "/usr/bin/ssh"):
            cmd = self._clone_cmd_for(url="https://gitlab.com/org/svc.git", ssh_on_path=ssh_on_path)

            assert "https://gitlab.com/org/svc.git" in cmd

    def test_an_unreachable_remote_names_the_auth_failure_not_a_missing_branch(self) -> None:
        """A remote that cannot be READ says nothing about whether the ref is there.

        ``git ls-remote`` prints nothing on stdout both when it is refused and when
        it successfully lists an absent ref, so reading stdout alone reported every
        auth failure as "branch not found". The exit code is what separates the two.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            unreachable = tmp_path / "no-such-remote.git"

            repo = config_mod.E2ERepo(name="specs-repo", url=str(unreachable), branch="feature/e2e")
            with (
                patch.object(e2e_runners_mod, "get_data_dir", return_value=tmp_path / "e2e-repos"),
                pytest.raises(e2e_runners_mod.E2eSpecsRemoteUnreachableError) as exc_info,
            ):
                e2e_runners_mod.clone_or_update_e2e_repo(repo, "xy/us99-sample-branch")

            message = str(exc_info.value)
            assert "AUTHENTICATION" in message
            assert "UNKNOWN" in message
            assert "GITLAB_TOKEN" in message
            assert "not found" not in message

    def test_a_failure_whose_ref_is_present_propagates_the_real_error(self) -> None:
        """Only a genuinely absent ref may be reported as one.

        Reporting every ``CommandFailedError`` as "branch not found" sends the reader
        hunting a ref that ``git ls-remote`` demonstrably lists, while the real git
        stderr is discarded. Here the ref EXISTS and the fetch fails for an unrelated
        reason (the cache directory is not a git repository).
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            upstream = _make_upstream_with_branches(tmp_path, ("feature/e2e",))
            # Present but not a repository, so `git -C <cache> fetch` fails while the
            # ref itself is on the remote.
            e2e_specs_mod.checkout_path(tmp_path / "e2e-repos", "demo-svc", "feature/e2e").mkdir(parents=True)

            repo = config_mod.E2ERepo(name="demo-svc", url=str(upstream), branch="feature/e2e")
            with (
                patch.object(e2e_runners_mod, "get_data_dir", return_value=tmp_path / "e2e-repos"),
                pytest.raises(utils_run_mod.CommandFailedError),
            ):
                e2e_runners_mod.clone_or_update_e2e_repo(repo)

    def test_ensure_external_e2e_dependencies_runs_npm_ci_for_locked_project(self) -> None:
        """Managed external clones install their Playwright project deps before running."""
        with tempfile.TemporaryDirectory() as tmp:
            playwright_root = Path(tmp) / "clone" / "e2e"
            playwright_root.mkdir(parents=True)
            (playwright_root / "package.json").write_text('{"scripts":{}}\n')
            (playwright_root / "package-lock.json").write_text("{}\n")

            with patch.object(e2e_runners_mod, "run_checked") as mock_run:
                e2e_runners_mod.ensure_external_e2e_dependencies(playwright_root)

            mock_run.assert_called_once_with(["npm", "ci"], cwd=playwright_root)

    def test_ensure_external_e2e_dependencies_skips_populated_node_modules(self) -> None:
        """A populated dependency directory is reused instead of reinstalling on every run."""
        with tempfile.TemporaryDirectory() as tmp:
            playwright_root = Path(tmp) / "clone" / "e2e"
            package_dir = playwright_root / "node_modules" / "@playwright"
            package_dir.mkdir(parents=True)
            (playwright_root / "package.json").write_text('{"scripts":{}}\n')

            with patch.object(e2e_runners_mod, "run_checked") as mock_run:
                e2e_runners_mod.ensure_external_e2e_dependencies(playwright_root)

            mock_run.assert_not_called()


class TestExternalE2eBrowsers(TestCase):
    """Browser binaries are provisioned separately from node dependencies.

    They are independently satisfiable -- a warm ``node_modules`` says nothing about
    whether a browser exists -- so folding them into one early return means a repeat
    run can never acquire the browser it is missing.
    """

    def _clone(self, tmp: str, *, node_modules: bool) -> Path:
        playwright_root = Path(tmp) / "clone" / "e2e"
        playwright_root.mkdir(parents=True)
        (playwright_root / "package.json").write_text('{"scripts":{}}\n')
        (playwright_root / "package-lock.json").write_text("{}\n")
        if node_modules:
            (playwright_root / "node_modules" / "@playwright" / "test").mkdir(parents=True)
        return playwright_root

    def _run(self, playwright_root: Path, *, browsers: Path) -> list[list[str]]:
        calls: list[list[str]] = []
        with (
            patch.dict(os.environ, {"PLAYWRIGHT_BROWSERS_PATH": str(browsers)}),
            patch.object(e2e_runners_mod, "run_checked", side_effect=lambda cmd, **_kw: calls.append(list(cmd))),
        ):
            e2e_runners_mod.ensure_external_e2e_dependencies(playwright_root)
        return calls

    def test_a_missing_browser_is_installed_from_the_clone(self) -> None:
        """Installed from the clone's own pin, so it matches whatever that repo asks for."""
        with tempfile.TemporaryDirectory() as tmp:
            playwright_root = self._clone(tmp, node_modules=True)

            calls = self._run(playwright_root, browsers=Path(tmp) / "no-browsers")

            assert ["npx", "playwright", "install", "chromium"] in calls

    def test_a_warm_node_modules_no_longer_blocks_the_browser_install(self) -> None:
        """The regression: the early return made this a no-op on exactly a repeat run's state."""
        with tempfile.TemporaryDirectory() as tmp:
            playwright_root = self._clone(tmp, node_modules=True)

            calls = self._run(playwright_root, browsers=Path(tmp) / "no-browsers")

            assert not any(call[:1] == ["npm"] for call in calls)
            assert ["npx", "playwright", "install", "chromium"] in calls

    def test_an_image_baked_headless_shell_still_installs_the_clones_pinned_browser(self) -> None:
        """The image-baked headless shell is not the clone's pin; the clone's install is a no-op on a match."""
        with tempfile.TemporaryDirectory() as tmp:
            playwright_root = self._clone(tmp, node_modules=True)
            browsers = Path(tmp) / "browsers"
            (browsers / "chromium_headless_shell-9999").mkdir(parents=True)

            calls = self._run(playwright_root, browsers=browsers)

            assert calls == [["npx", "playwright", "install", "chromium"]]

    def test_a_project_without_playwright_installs_no_browser(self) -> None:
        """A managed clone that is not a Playwright project must not download one."""
        with tempfile.TemporaryDirectory() as tmp:
            playwright_root = self._clone(tmp, node_modules=False)

            calls = self._run(playwright_root, browsers=Path(tmp) / "no-browsers")

            assert not any("playwright" in call for call in calls)


# ── overlay_e2e_repo (the get_e2e_config -> E2ERepo builder) ───────────


class TestOverlayE2eRepo(TestCase):
    """``overlay_e2e_repo`` lifts an overlay's ``get_e2e_config`` into an ``E2ERepo``."""

    def test_url_and_ref_build_an_e2e_repo(self) -> None:
        """A config with both ``url`` and ``ref`` yields an ``E2ERepo`` carrying them."""
        repo = e2e_runners_mod.overlay_e2e_repo(
            {
                "project_path": "org-eng/widget-app",
                "url": "git@example.com:org-eng/widget-app.git",
                "ref": "migration-branch",
                "e2e_dir": "e2e",
            },
        )
        assert repo is not None
        assert repo.name == "widget-app"
        assert repo.url == "git@example.com:org-eng/widget-app.git"
        assert repo.branch == "migration-branch"
        assert repo.e2e_dir == "e2e"

    def test_name_falls_back_to_overlay_e2e_without_project_path(self) -> None:
        """No ``project_path`` still builds a repo, named ``overlay-e2e``."""
        repo = e2e_runners_mod.overlay_e2e_repo(
            {"url": "git@example.com:org/svc.git", "ref": "main"},
        )
        assert repo is not None
        assert repo.name == "overlay-e2e"
        assert repo.e2e_dir == "e2e"

    def test_missing_url_returns_none(self) -> None:
        """No ``url`` (e.g. the trigger-ci-only shape) keeps the legacy path: ``None``."""
        assert e2e_runners_mod.overlay_e2e_repo({"project_path": "org/svc", "ref": "main"}) is None

    def test_missing_ref_returns_none(self) -> None:
        """A ``url`` with no ``ref`` cannot pin a checkout — ``None``."""
        assert e2e_runners_mod.overlay_e2e_repo({"url": "git@example.com:org/svc.git"}) is None

    def test_empty_config_returns_none(self) -> None:
        """An overlay with no e2e config (``{}``) yields ``None`` (legacy behaviour)."""
        assert e2e_runners_mod.overlay_e2e_repo({}) is None


# ── resolve_external_specs_path (overlay_repo branch) ─────────────────


class TestResolveExternalSpecsPathOverlayRepo(TestCase):
    """``resolve_external_specs_path`` clones the overlay's own repo when supplied."""

    def setUp(self) -> None:
        # An exported T3_PRIVATE_TESTS now outranks the overlay's default repo, so
        # these clone-path assertions are only meaningful with it unset.
        self.enterContext(patch.dict(os.environ))
        os.environ.pop("T3_PRIVATE_TESTS", None)

    def test_overlay_repo_clones_at_ref_when_no_named_repo(self) -> None:
        """With ``overlay_repo`` and no ``--repo``, the overlay repo clones at its ``ref``."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            upstream = _make_upstream_with_branches(tmp_path, ("migration-branch",))
            overlay_repo = config_mod.E2ERepo(
                name="widget-app",
                url=str(upstream),
                branch="migration-branch",
                e2e_dir="e2e",
            )

            with (
                patch.object(e2e_runners_mod, "get_data_dir", return_value=tmp_path / "e2e-repos"),
                patch.object(e2e_runners_mod, "ensure_external_e2e_dependencies") as mock_install,
                e2e_runners_mod.resolve_external_specs_path("", "", overlay_repo=overlay_repo) as root,
            ):
                pass

            expected = e2e_specs_mod.checkout_path(tmp_path / "e2e-repos", "widget-app", "migration-branch")
            assert root == expected / "e2e"
            mock_install.assert_called_once_with(root)
            head = subprocess.run(
                [_GIT, "-C", str(root.parent), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            assert head == "migration-branch"

    def test_branch_override_wins_over_overlay_ref(self) -> None:
        """A ``--branch``/``--ref`` override checks out that branch, not the overlay's ``ref``."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            upstream = _make_upstream_with_branches(tmp_path, ("migration-branch", "open-mr-branch"))
            overlay_repo = config_mod.E2ERepo(
                name="widget-app",
                url=str(upstream),
                branch="migration-branch",
                e2e_dir="e2e",
            )

            with (
                patch.object(e2e_runners_mod, "get_data_dir", return_value=tmp_path / "e2e-repos"),
                patch.object(e2e_runners_mod, "ensure_external_e2e_dependencies"),
                e2e_runners_mod.resolve_external_specs_path("", "open-mr-branch", overlay_repo=overlay_repo) as root,
            ):
                pass

            head = subprocess.run(
                [_GIT, "-C", str(root.parent), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                text=True,
                check=True,
            ).stdout.strip()
            assert head == "open-mr-branch"

    def test_named_repo_takes_precedence_over_overlay_repo(self) -> None:
        """An explicit ``--repo`` still wins — the overlay repo is only the default."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            named_base = tmp_path / "named-base"
            named_base.mkdir()
            overlay_base = tmp_path / "overlay-base"
            overlay_base.mkdir()
            named = _make_upstream_with_branches(named_base, ("named-branch",))
            overlay_up = _make_upstream_with_branches(overlay_base, ("migration-branch",))
            named_repo = config_mod.E2ERepo(name="named-svc", url=str(named), branch="named-branch")
            overlay_repo = config_mod.E2ERepo(name="widget-app", url=str(overlay_up), branch="migration-branch")

            with (
                patch.object(e2e_runners_mod, "get_data_dir", return_value=tmp_path / "e2e-repos"),
                patch.object(e2e_runners_mod, "load_e2e_repos", return_value=[named_repo]),
                patch.object(e2e_runners_mod, "ensure_external_e2e_dependencies"),
                e2e_runners_mod.resolve_external_specs_path("named-svc", "", overlay_repo=overlay_repo) as root,
            ):
                pass

            assert root.parent.parent.name == "named-svc"

    def test_no_overlay_repo_and_no_named_repo_is_unresolvable(self) -> None:
        """Neither source declared leaves nothing to run — exit 1, not a silent empty run."""
        with (
            pytest.raises(e2e_runners_mod.E2eSpecsResolutionError) as exc_info,
            e2e_runners_mod.resolve_external_specs_path("", "", overlay_repo=None),
        ):
            pass
        assert exc_info.value.exit_code == 1

    def test_no_overlay_repo_branch_without_repo_is_unresolvable(self) -> None:
        """``--branch`` cannot conjure a source: with neither repo declared it is exit 1."""
        with (
            pytest.raises(e2e_runners_mod.E2eSpecsResolutionError) as exc_info,
            e2e_runners_mod.resolve_external_specs_path("", "some-branch", overlay_repo=None),
        ):
            pass
        assert exc_info.value.exit_code == 1


class TestOverlayRepoIsTheTopRankedDefaultSource(TestCase):
    """Only ``--repo`` outranks the overlay's declared repo; nothing else is consulted.

    Specs live in the repo that owns them, reached by a declared ``url`` + ``ref``.
    A stray ``T3_PRIVATE_TESTS`` in the environment is not a source of specs and
    must not divert the run to some unrelated checkout.
    """

    def setUp(self) -> None:
        self.enterContext(patch.dict(os.environ))
        self.tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.stray = Path(self.tmp) / "stray-checkout"
        self.stray.mkdir()
        self.overlay_repo = config_mod.E2ERepo(
            name="widget-app",
            url="git@example.invalid:org/widget-app.git",
            branch="migration-branch",
            e2e_dir="e2e",
        )

    def test_overlay_repo_wins_over_a_stray_exported_directory(self) -> None:
        os.environ["T3_PRIVATE_TESTS"] = str(self.stray)
        cloned = Path(self.tmp) / "cloned"
        with (
            patch.object(e2e_runners_mod, "clone_or_update_e2e_repo", return_value=cloned) as mock_clone,
            patch.object(e2e_runners_mod, "ensure_external_e2e_dependencies"),
            e2e_runners_mod.resolve_external_specs_path("", "", overlay_repo=self.overlay_repo) as root,
        ):
            pass
        assert root == cloned
        assert root != self.stray
        mock_clone.assert_called_once()

    def test_named_repo_still_beats_the_overlay_repo(self) -> None:
        named = config_mod.E2ERepo(name="named-svc", url="git@example.invalid:org/named.git", branch="main")
        cloned = Path(self.tmp) / "cloned"
        with (
            patch.object(e2e_runners_mod, "load_e2e_repos", return_value=[named]),
            patch.object(e2e_runners_mod, "clone_or_update_e2e_repo", return_value=cloned) as mock_clone,
            patch.object(e2e_runners_mod, "ensure_external_e2e_dependencies"),
            e2e_runners_mod.resolve_external_specs_path("named-svc", "", overlay_repo=self.overlay_repo) as root,
        ):
            pass
        assert root == cloned
        assert mock_clone.call_args[0][0].name == "named-svc"

    def test_branch_override_reaches_the_overlay_clone(self) -> None:
        os.environ["T3_PRIVATE_TESTS"] = str(self.stray)
        cloned = Path(self.tmp) / "cloned"
        with (
            patch.object(e2e_runners_mod, "clone_or_update_e2e_repo", return_value=cloned) as mock_clone,
            patch.object(e2e_runners_mod, "ensure_external_e2e_dependencies"),
            e2e_runners_mod.resolve_external_specs_path("", "open-mr-branch", overlay_repo=self.overlay_repo) as root,
        ):
            pass
        assert root == cloned
        assert mock_clone.call_args[0][1] == "open-mr-branch"


# ── e2e external --repo ───────────────────────────────────────────────


class TestE2eExternalRepo(_RegisteredCheckoutTestCase):
    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_external_repo_not_found_in_config_raises_system_exit_1(self) -> None:
        """A named E2E repo not in config is a misconfig — exit 1."""
        with (
            patch.object(e2e_runners_mod, "load_e2e_repos", return_value=[]),
            pytest.raises(SystemExit) as exc_info,
        ):
            call_command("e2e", "external", repo="nonexistent")
        assert exc_info.value.code == 1

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_external_repo_uses_cloned_path(self) -> None:
        """Playwright runs from the cloned repo's e2e_dir when --repo is given."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            playwright_root = tmp_path / "clone" / "e2e"
            playwright_root.mkdir(parents=True)

            wt_dir = tmp_path / "worktree"
            wt_dir.mkdir()
            ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/repo-e2e")
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
                state=Worktree.State.SERVICES_UP,
            )

            repo = config_mod.E2ERepo(name="demo-svc", url="git@example.com:org/svc.git", branch="feature/e2e")
            mock_result = MagicMock(returncode=0)
            with (
                patch.dict("os.environ", {"T3_ORIG_CWD": str(wt_dir)}),
                patch.object(e2e_runners_mod, "get_data_dir", return_value=tmp_path / "e2e-repos"),
                patch.object(e2e_runners_mod, "load_e2e_repos", return_value=[repo]),
                patch.object(e2e_runners_mod, "clone_or_update_e2e_repo", return_value=playwright_root),
                patch.object(e2e_runners_mod, "ensure_external_e2e_dependencies") as mock_install,
                patch.object(e2e_disc_mod, "get_service_port", return_value=4200),
                patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
            ):
                result = cast("str", call_command("e2e", "external", repo="demo-svc"))

        assert "passed" in result
        mock_install.assert_called_once_with(playwright_root)
        run_cwd = mock_run.call_args[1]["cwd"]
        assert str(run_cwd) == str(playwright_root)

    def _run_external_capturing_ref(self, captured: dict[str, str], **call_kwargs: object) -> None:
        """Drive ``e2e external --repo`` with a stubbed clone that records the ref override."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            playwright_root = tmp_path / "clone" / "e2e"
            playwright_root.mkdir(parents=True)
            wt_dir = tmp_path / "worktree"
            wt_dir.mkdir()
            ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/branch-ref")
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
                state=Worktree.State.SERVICES_UP,
            )

            def fake_clone(_repo: object, branch_override: str = "") -> Path:
                captured["ref"] = branch_override
                return playwright_root

            repo = config_mod.E2ERepo(name="demo-svc", url="git@example.com:org/svc.git", branch="feature/e2e")
            with (
                patch.dict("os.environ", {"T3_ORIG_CWD": str(wt_dir)}),
                patch.object(e2e_runners_mod, "get_data_dir", return_value=tmp_path / "e2e-repos"),
                patch.object(e2e_runners_mod, "load_e2e_repos", return_value=[repo]),
                patch.object(e2e_runners_mod, "clone_or_update_e2e_repo", side_effect=fake_clone),
                patch.object(e2e_disc_mod, "get_service_port", return_value=4200),
                patch.object(utils_run_mod, "Popen", _popen_for(MagicMock(returncode=0))),
            ):
                call_command("e2e", "external", repo="demo-svc", **call_kwargs)

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_branch_option_threads_to_clone(self) -> None:
        """``--branch`` is forwarded to the clone as the specs ref override."""
        captured: dict[str, str] = {}
        self._run_external_capturing_ref(captured, branch="mr/working-branch")
        assert captured["ref"] == "mr/working-branch"

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_no_branch_preserves_default_ref(self) -> None:
        """Omitting ``--branch`` forwards an empty override — clone keeps ``repo.branch``."""
        captured: dict[str, str] = {}
        self._run_external_capturing_ref(captured)
        assert captured["ref"] == ""

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_branch_not_found_exits_1_with_message(self) -> None:
        """A missing specs ref surfaces ``E2eBranchNotFoundError`` as a clean exit 1."""
        repo = config_mod.E2ERepo(name="demo-svc", url="git@example.com:org/svc.git", branch="feature/e2e")
        with (
            patch.object(e2e_runners_mod, "load_e2e_repos", return_value=[repo]),
            patch.object(
                e2e_runners_mod,
                "clone_or_update_e2e_repo",
                side_effect=e2e_runners_mod.E2eBranchNotFoundError(name="demo-svc", ref="gone", url="git@x:o/s.git"),
            ),
            pytest.raises(SystemExit) as exc_info,
        ):
            call_command("e2e", "external", repo="demo-svc", branch="gone")
        assert exc_info.value.code == 1

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_branch_without_any_specs_source_is_rejected(self) -> None:
        """``--branch`` cannot name a source: an overlay with no e2e repo is exit 1."""
        with pytest.raises(SystemExit) as exc_info:
            call_command("e2e", "external", branch="mr/working-branch")
        assert exc_info.value.code == 1

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_external_repo_git_failure_surfaces_error(self) -> None:
        """subprocess.CalledProcessError from git is raised to the caller."""
        repo = config_mod.E2ERepo(name="demo-svc", url="git@example.com:org/svc.git", branch="feature/e2e")
        git_failure = subprocess.CalledProcessError(1, "git")
        with (
            patch.object(e2e_runners_mod, "load_e2e_repos", return_value=[repo]),
            patch.object(e2e_runners_mod, "clone_or_update_e2e_repo", side_effect=git_failure),
            patch.object(e2e_disc_mod, "get_service_port", return_value=4200),
            pytest.raises(subprocess.CalledProcessError),
        ):
            call_command("e2e", "external", repo="demo-svc")

    @_patch_overlays(_OVERLAY_REPO_OVERLAY)
    @override_settings(**SETTINGS)
    def test_external_uses_overlay_repo_at_ref_without_named_repo(self) -> None:
        """The overlay's own ``get_e2e_config`` repo clones at its ``ref`` with no ``--repo``.

        End-to-end through ``e2e external`` → ``get_e2e_config`` → ``overlay_e2e_repo``
        → ``resolve_external_specs_path``: the runner sources the suite from the
        overlay-declared repo+ref.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            upstream = _make_upstream_with_branches(tmp_path, ("migration-branch",))
            wt_dir = tmp_path / "worktree"
            wt_dir.mkdir()
            ticket = Ticket.objects.create(overlay="test", issue_url="https://example.com/issues/overlay-repo-e2e")
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
                state=Worktree.State.SERVICES_UP,
            )

            mock_result = MagicMock(returncode=0)
            with (
                patch.dict(
                    "os.environ",
                    {"T3_ORIG_CWD": str(wt_dir), "T3_TEST_OVERLAY_E2E_URL": str(upstream)},
                ),
                patch.object(e2e_runners_mod, "get_data_dir", return_value=tmp_path / "e2e-repos"),
                patch.object(e2e_runners_mod, "ensure_external_e2e_dependencies"),
                patch.object(e2e_disc_mod, "get_service_port", return_value=4200),
                patch.object(utils_run_mod, "Popen", _popen_for(mock_result)) as mock_run,
            ):
                result = cast("str", call_command("e2e", "external"))

                assert "passed" in result
                run_cwd = Path(mock_run.call_args[1]["cwd"])
                expected = e2e_specs_mod.checkout_path(tmp_path / "e2e-repos", "widget-app", "migration-branch")
                assert run_cwd == expected / "e2e"
                head = subprocess.run(
                    [_GIT, "-C", str(run_cwd.parent), "rev-parse", "--abbrev-ref", "HEAD"],
                    capture_output=True,
                    text=True,
                    check=True,
                ).stdout.strip()
                assert head == "migration-branch"


class TestE2EResolveTarget(TestCase):
    """`--target` resolution is deterministic and drives `T3_E2E_TARGET`."""

    def test_explicit_values_are_normalized(self) -> None:
        cmd = e2e_mod.Command()
        for raw, expected in [
            ("dev", "dev"),
            ("qa", "qa"),
            ("local", "local"),
            ("stack", "stack"),
            ("DEV", "dev"),
            (" QA ", "qa"),
            (" Local ", "local"),
            (" Stack ", "stack"),
        ]:
            with self.subTest(raw=raw):
                assert cmd._resolve_target(raw) == expected

    def test_invalid_value_exits(self) -> None:
        with pytest.raises(SystemExit):
            e2e_mod.Command()._resolve_target("staging")

    def test_empty_infers_from_base_url(self) -> None:
        cmd = e2e_mod.Command()
        with patch.dict(os.environ, {"BASE_URL": "https://app-development.example.com"}, clear=False):
            assert cmd._resolve_target("") == "dev"
        env_no_base = {k: v for k, v in os.environ.items() if k != "BASE_URL"}
        with patch.dict(os.environ, env_no_base, clear=True):
            assert cmd._resolve_target("") == "local"

    def test_build_env_exports_t3_e2e_target(self) -> None:
        with (
            patch.object(e2e_runners_mod, "get_overlay") as get_overlay,
            patch.object(e2e_runners_mod, "_find_env_cache", return_value=None),
        ):
            get_overlay.return_value.env_extras.return_value = {}
            env = e2e_runners_mod.build_e2e_env("https://tenant-qa.example.com", target="qa")
        assert env["T3_E2E_TARGET"] == "qa"
        assert env["BASE_URL"] == "https://tenant-qa.example.com"
        assert env["CI"] == "1"
