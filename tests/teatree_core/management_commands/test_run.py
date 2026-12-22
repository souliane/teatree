"""Tests for the run management command."""

import io
import json
import os
import sys
import tempfile
from contextlib import nullcontext
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.test import TestCase, override_settings

import teatree.core.management.commands._e2e_discovery as e2e_disc_mod
import teatree.core.management.commands._e2e_runners as e2e_runners_mod
import teatree.core.management.commands.run as run_mod
import teatree.utils.run as utils_run_mod
import teatree.utils.singleton as singleton_mod
from teatree.core.models import Ticket, Worktree
from teatree.core.runners.service_launch import ServiceLauncher
from teatree.types import RunCommand
from teatree.utils.singleton import singleton
from tests.teatree_core.management_commands._overlays import (
    _EXTERNAL_RUNNER_OVERLAY,
    ENV_PRECEDENCE_OVERLAY,
    FULL_OVERLAY,
    MINIMAL_OVERLAY,
    PRE_RUN_OVERLAY,
    SETTINGS,
    MinimalOverlay,
    _patch_overlays,
)

pytestmark = pytest.mark.filterwarnings(
    "ignore:In Typer, only the parameter 'autocompletion' is supported.*:DeprecationWarning",
)


def _popen_mock(returncode: int = 0, stderr: str = "", *, stdout: str = "") -> MagicMock:
    """Build a ``Popen`` context-manager mock matching ``run_streamed``'s usage.

    ``run_streamed`` tees stderr (iterates ``proc.stderr``) then calls
    ``proc.wait()``; the mock exposes both so a test can assert the streamed
    command was invoked and drive the surfaced exit code.
    """
    proc = MagicMock()
    proc.stdout = iter(stdout.splitlines(keepends=True))
    proc.stderr = iter(stderr.splitlines(keepends=True))
    ctx = MagicMock()
    ctx.__enter__.return_value = proc
    ctx.__exit__.return_value = False
    process = MagicMock(return_value=ctx)

    def finish() -> int:
        counts = (process.call_args.kwargs.get("env") or {}).get("T3_PLAYWRIGHT_COUNTS_FILE")
        if counts and not Path(counts).exists():
            Path(counts).write_text(json.dumps({"failed" if returncode else "passed": 1}), encoding="utf-8")
        return returncode

    proc.wait.side_effect = finish
    return process


class EmptyTestArgvOverlay(MinimalOverlay):
    def test_command(self, worktree: Worktree) -> RunCommand:
        return RunCommand(cwd=Path(worktree.worktree_path))


# ── Run commands ───────────────────────────────────────────────────


class TestRunBackend(TestCase):
    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_starts_via_docker_compose(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt_dir = tmp_path / "backend"
            wt_dir.mkdir()
            ticket = Ticket.objects.create(overlay="test")
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="/tmp/backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
            )

            mock_config = MagicMock()
            mock_run = _popen_mock()
            with (
                patch.object(utils_run_mod, "Popen", mock_run),
                patch("teatree.config.load_config", return_value=mock_config),
            ):
                result = cast("str", call_command("run", "backend", path=str(wt_dir)))

            mock_run.assert_called_once()
            assert "docker-compose" in result.lower()

    @_patch_overlays(MINIMAL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_no_compose_file_returns_message(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt_dir = tmp_path / "backend"
            wt_dir.mkdir()
            ticket = Ticket.objects.create(overlay="test")
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="/tmp/backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
            )

            mock_config = MagicMock()
            with (
                patch("teatree.config.load_config", return_value=mock_config),
            ):
                result = cast("str", call_command("run", "backend", path=str(wt_dir)))

            assert "no docker-compose file" in result.lower()


class TestRunBuildFrontend(TestCase):
    """``run build-frontend`` surfaces every ``ServiceLauncher`` refusal as exit 1.

    The launcher reports ``ok=False`` for three distinct conditions — no command
    configured, a build already in flight, and a non-zero build exit. Each one
    means nothing was built, so each must stop the caller the way the sibling
    ``run tests`` / ``run lint`` already do; a production-build gate that exits 0
    having built nothing reports green to CI and to the loop.
    """

    @staticmethod
    def _register(tmp_path: Path) -> Path:
        wt_dir = tmp_path / "frontend"
        wt_dir.mkdir()
        ticket = Ticket.objects.create(overlay="test")
        Worktree.objects.create(
            overlay="test",
            ticket=ticket,
            repo_path="/tmp/frontend",
            branch="feature",
            extra={"worktree_path": str(wt_dir)},
        )
        return wt_dir

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_calls_overlay_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt_dir = self._register(Path(tmp))

            mock_run = _popen_mock()
            with patch.object(utils_run_mod, "Popen", mock_run):
                result = cast("str", call_command("run", "build-frontend", path=str(wt_dir)))

            mock_run.assert_called_once()
            # build-frontend now routes through ServiceLauncher (pre-run steps
            # then the command); the launcher reports the service + exit code.
            assert "build-frontend" in result.lower()
            assert "rc=0" in result

    @_patch_overlays(MINIMAL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_no_command_raises_system_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt_dir = self._register(Path(tmp))

            with pytest.raises(SystemExit) as exc_info:
                call_command("run", "build-frontend", path=str(wt_dir))

            assert exc_info.value.code == 1

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_build_already_in_flight_raises_system_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt_dir = self._register(tmp_path)
            worktree = Worktree.objects.get(extra__worktree_path=str(wt_dir))
            held = ServiceLauncher(worktree, "build-frontend")

            with (
                patch.object(singleton_mod, "DATA_DIR", tmp_path),
                singleton(held._lock_name()),
                pytest.raises(SystemExit) as exc_info,
            ):
                call_command("run", "build-frontend", path=str(wt_dir))

            assert exc_info.value.code == 1

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_failing_build_raises_system_exit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt_dir = self._register(Path(tmp))

            with (
                patch.object(utils_run_mod, "Popen", _popen_mock(returncode=1)),
                pytest.raises(SystemExit) as exc_info,
            ):
                call_command("run", "build-frontend", path=str(wt_dir))

            assert exc_info.value.code == 1


class TestRunTests(TestCase):
    @_patch_overlays(f"{__name__}.EmptyTestArgvOverlay")
    @override_settings(**SETTINGS)
    def test_tail_arguments_do_not_replace_a_missing_test_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ticket = Ticket.objects.create(overlay="test")
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="sample/project",
                branch="feature",
                extra={"worktree_path": tmp},
            )
            for args in ([], [" "]):
                stderr = io.StringIO()
                with (
                    self.subTest(args=args),
                    patch.object(EmptyTestArgvOverlay, "test_command", return_value=RunCommand(args=args)),
                    pytest.raises(SystemExit) as exc_info,
                ):
                    call_command("run", "tests", "--path", tmp, "--", sys.executable, "-c", "pass", stderr=stderr)
                assert exc_info.value.code == 1
                assert "not tested" in stderr.getvalue().lower()

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_calls_overlay_test_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt_dir = tmp_path / "backend"
            wt_dir.mkdir()
            ticket = Ticket.objects.create(overlay="test")
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="/tmp/backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
            )

            mock_run = _popen_mock()
            with patch.object(utils_run_mod, "Popen", mock_run):
                result = cast("str", call_command("run", "tests", path=str(wt_dir)))

            mock_run.assert_called_once()
            assert "completed" in result.lower()

    @_patch_overlays(PRE_RUN_OVERLAY)
    @override_settings(**SETTINGS)
    def test_runs_overlay_pre_test_steps_before_dispatch(self) -> None:
        """``run tests`` executes ``runtime.pre_run_steps(worktree, "tests")`` first.

        The same prerequisite seam every service launch uses (ServiceLauncher),
        so an overlay can keep its test environment fast and correct — e.g.
        clone/refresh a reusable test DB — without each caller re-deciding the
        prerequisites.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt_dir = tmp_path / "backend"
            wt_dir.mkdir()
            ticket = Ticket.objects.create(overlay="test")
            worktree = Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="/tmp/backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
            )

            mock_run = _popen_mock()
            with patch.object(utils_run_mod, "Popen", mock_run):
                result = cast("str", call_command("run", "tests", path=str(wt_dir)))

            worktree.refresh_from_db()
            assert (worktree.extra or {}).get("pre_run_log") == ["tests"]
            assert "completed" in result.lower()

    @_patch_overlays(ENV_PRECEDENCE_OVERLAY)
    @override_settings(**SETTINGS)
    def test_run_command_env_wins_over_env_extra_and_process_env(self) -> None:
        """``RunCommand.env`` is the last word on a key all three layers name.

        An overlay pins a value on the command precisely when the run is only
        correct under it; a worktree variant exporting the same key through
        ``env_extra``, or an ambient value inherited from the caller, must not
        be able to redirect that run.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt_dir = tmp_path / "backend"
            wt_dir.mkdir()
            ticket = Ticket.objects.create(overlay="test")
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="/tmp/backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
            )

            mock_run = _popen_mock()
            with (
                patch.object(utils_run_mod, "Popen", mock_run),
                patch.dict(os.environ, {"SHOP_REGION": "from-process"}),
            ):
                call_command("run", "tests", path=str(wt_dir))

            forwarded = mock_run.call_args.kwargs["env"]
            assert forwarded["SHOP_REGION"] == "from-command"
            assert forwarded["ONLY_EXTRA"] == "x"

    @_patch_overlays(MINIMAL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_no_command_raises_system_exit(self) -> None:
        """`run tests` with no configured test command is a genuine failure.

        The caller explicitly asked to run the suite; an overlay that cannot
        run tests must stop the caller (CI/loop), not exit 0.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt_dir = tmp_path / "backend"
            wt_dir.mkdir()
            ticket = Ticket.objects.create(overlay="test")
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="/tmp/backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
            )

            with pytest.raises(SystemExit) as exc_info:
                call_command("run", "tests", path=str(wt_dir))

            assert exc_info.value.code == 1


class TestRunTestsFailureExitCode(TestCase):
    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_failing_suite_raises_system_exit_1(self) -> None:
        """A non-zero test runner exit must surface as SystemExit(1).

        Regression: `return f"Tests failed (exit {rc})."` left the
        process exiting 0, so CI/loop saw green on a failing suite.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt_dir = tmp_path / "backend"
            wt_dir.mkdir()
            ticket = Ticket.objects.create(overlay="test")
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="/tmp/backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
            )

            with (
                patch.object(utils_run_mod, "Popen", _popen_mock(returncode=1)),
                pytest.raises(SystemExit) as exc_info,
            ):
                call_command("run", "tests", path=str(wt_dir))

            assert exc_info.value.code == 1


class TestRunE2e(TestCase):
    @_patch_overlays(_EXTERNAL_RUNNER_OVERLAY)
    @override_settings(**SETTINGS)
    def test_external_runner_receives_resolved_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            specs_dir = Path(tmp) / "specs"
            specs_dir.mkdir()
            mock_run = _popen_mock(stdout="Running 1 test using 1 worker\n1 passed (1.0s)\n")
            with (
                patch.dict(os.environ, {"BASE_URL": "https://dev.example"}),
                patch.object(
                    e2e_runners_mod, "resolve_external_specs_path", return_value=nullcontext(specs_dir)
                ) as resolve_specs,
                patch.object(utils_run_mod, "Popen", mock_run),
            ):
                result = cast("str", call_command("run", "e2e", "e2e/order-summary.spec.ts"))

            assert "passed" in result.lower()
            assert resolve_specs.call_args.args[1] == ""
            assert mock_run.call_args.args[0][:3] == ["npx", "playwright", "test"]


class TestRunLint(TestCase):
    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_calls_overlay_lint_command(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt_dir = tmp_path / "backend"
            wt_dir.mkdir()
            ticket = Ticket.objects.create(overlay="test")
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="/tmp/backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
            )

            mock_run = _popen_mock()
            with patch.object(utils_run_mod, "Popen", mock_run):
                result = cast("str", call_command("run", "lint", path=str(wt_dir)))

            mock_run.assert_called_once()
            assert "completed" in result.lower()

    @_patch_overlays(MINIMAL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_no_command_raises_system_exit(self) -> None:
        """`run lint` with no configured lint command is a genuine failure.

        The caller explicitly asked to lint; an overlay that cannot lint must
        stop the caller (CI/loop), not exit 0.
        """
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt_dir = tmp_path / "backend"
            wt_dir.mkdir()
            ticket = Ticket.objects.create(overlay="test")
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="/tmp/backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
            )

            with pytest.raises(SystemExit) as exc_info:
                call_command("run", "lint", path=str(wt_dir))

            assert exc_info.value.code == 1

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_failing_lint_raises_system_exit_1(self) -> None:
        """A non-zero lint exit must surface as SystemExit(1) so CI/loop sees red."""
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt_dir = tmp_path / "backend"
            wt_dir.mkdir()
            ticket = Ticket.objects.create(overlay="test")
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="/tmp/backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
            )

            with (
                patch.object(utils_run_mod, "Popen", _popen_mock(returncode=1)),
                pytest.raises(SystemExit) as exc_info,
            ):
                call_command("run", "lint", path=str(wt_dir))

            assert exc_info.value.code == 1


@_patch_overlays(FULL_OVERLAY)
@override_settings(**SETTINGS)
class TestRunVerify(TestCase):
    def setUp(self) -> None:
        self.checkout = str(Path(self.enterContext(tempfile.TemporaryDirectory())).resolve())
        self.worktree = Worktree.objects.create(
            overlay="test",
            ticket=Ticket.objects.create(overlay="test"),
            repo_path=self.checkout,
            branch="verify-services",
            state=Worktree.State.SERVICES_UP,
            extra={"worktree_path": self.checkout},
        )
        self.http = self.enterContext(patch.object(run_mod.urllib.request, "urlopen"))
        self.http.return_value.__enter__.return_value.status = 200

    def test_verification_reports_when_no_http_service_was_probed(self) -> None:
        for ports in ({}, {"postgres": 5432, "redis": 6379}):
            stderr = io.StringIO()
            with self.subTest(ports=ports), patch.object(run_mod, "get_worktree_ports", return_value=ports):
                with pytest.raises(SystemExit) as stopped:
                    call_command("run", "verify", path=self.checkout, stderr=stderr)
                assert stopped.value.code == 1
                assert "no HTTP service" in stderr.getvalue()
                self.http.assert_not_called()
                self.worktree.refresh_from_db()
                assert self.worktree.state == Worktree.State.SERVICES_UP

    def test_verifies_endpoints_and_advances_fsm(self) -> None:
        with patch.object(run_mod, "get_worktree_ports", return_value={"backend": 8001}):
            result = call_command("run", "verify", path=self.checkout)

        self.worktree.refresh_from_db()
        assert self.worktree.state == result["state"] == Worktree.State.READY
        assert self.worktree.extra["urls"] == result["urls"] == {"backend": "http://localhost:8001"}

    def test_merges_env_health_endpoints(self) -> None:
        with (
            patch.object(run_mod, "get_worktree_ports", return_value={"backend": 8001}),
            patch.dict(os.environ, {"T3_HEALTH_ENDPOINTS": "backend:/api/health"}),
        ):
            call_command("run", "verify", path=self.checkout)

        self.http.assert_called_once_with("http://localhost:8001/api/health", timeout=5)

    def test_skips_postgres_and_redis(self) -> None:
        with patch.object(
            run_mod, "get_worktree_ports", return_value={"backend": 8001, "postgres": 5432, "redis": 6379}
        ):
            result = call_command("run", "verify", path=self.checkout)

        self.http.assert_called_once()
        assert result["checks"].keys() == result["urls"].keys() == {"backend"}


class TestRunServices(TestCase):
    pass  # No standalone services tests in the original file — placeholder for future tests


class TestPlaywrightOptions:
    def test_update_snapshots_flag(self) -> None:
        opts = e2e_runners_mod.PlaywrightOptions(update_snapshots=True)
        args = opts.to_args()
        assert "--update-snapshots=changed" in args
        assert "--reporter=list" in args

    def test_no_update_snapshots(self) -> None:
        opts = e2e_runners_mod.PlaywrightOptions()
        args = opts.to_args()
        assert not [arg for arg in args if arg.startswith("--update-snapshots")]


class TestDetectLocalPort:
    def test_returns_port_when_listening(self) -> None:
        with patch("teatree.core.management.commands._e2e_discovery.socket.socket") as mock_sock_cls:
            mock_sock = MagicMock()
            mock_sock_cls.return_value.__enter__ = MagicMock(return_value=mock_sock)
            mock_sock_cls.return_value.__exit__ = MagicMock(return_value=False)
            mock_sock.connect_ex.return_value = 0
            assert e2e_disc_mod.detect_local_port(8080) == 8080

    def test_returns_none_when_not_listening(self) -> None:
        with patch("teatree.core.management.commands._e2e_discovery.socket.socket") as mock_sock_cls:
            mock_sock = MagicMock()
            mock_sock_cls.return_value.__enter__ = MagicMock(return_value=mock_sock)
            mock_sock_cls.return_value.__exit__ = MagicMock(return_value=False)
            mock_sock.connect_ex.return_value = 1
            assert e2e_disc_mod.detect_local_port(8080) is None


class TestDiscoverFrontendPort:
    def test_returns_docker_port_when_compose_reports_it(self) -> None:
        with (
            patch.object(e2e_disc_mod, "ticket_frontend_projects", return_value=["project"]),
            patch.object(e2e_disc_mod, "get_service_port", return_value=4201),
        ):
            assert e2e_disc_mod.discover_frontend_port(MagicMock()) == 4201

    def test_scans_local_ports_as_final_fallback(self) -> None:
        with (
            patch.object(e2e_disc_mod, "ticket_frontend_projects", return_value=["project"]),
            patch.object(e2e_disc_mod, "get_service_port", return_value=None),
            patch.object(e2e_disc_mod, "detect_local_port", side_effect=lambda p: 4203 if p == 4203 else None),
        ):
            assert e2e_disc_mod.discover_frontend_port(MagicMock()) == 4203

    def test_returns_none_when_no_port_found(self) -> None:
        with (
            patch.object(e2e_disc_mod, "ticket_frontend_projects", return_value=["project"]),
            patch.object(e2e_disc_mod, "get_service_port", return_value=None),
            patch.object(e2e_disc_mod, "detect_local_port", return_value=None),
        ):
            assert e2e_disc_mod.discover_frontend_port(MagicMock()) is None


# NOTE: the former ``TestRunHealthChecks`` (``test_failed_health_check_reports_failure``
# and ``test_health_check_exception_reports_error``) was removed — the
# ``_run_health_checks`` run-command helper is gone; health checks now run inside
# ``WorktreeVerifyRunner``, whose failing-check and raising-check paths are covered
# by ``tests/teatree_core/test_worktree_verify_runner.py`` (``test_failing_check_reported``,
# ``test_exception_in_check_caught``). Those belong to the ``worktree verify`` surface,
# not the ``run`` command this file mirrors, so no rewrite lands here.


class TestRunBackendSurfacesComposeExit(TestCase):
    """A failed ``docker compose up`` must stop the caller, not report a started backend."""

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_nonzero_compose_exit_is_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            wt_dir = tmp_path / "backend"
            wt_dir.mkdir()
            ticket = Ticket.objects.create(overlay="test")
            Worktree.objects.create(
                overlay="test",
                ticket=ticket,
                repo_path="/tmp/backend",
                branch="feature",
                extra={"worktree_path": str(wt_dir)},
            )

            mock_config = MagicMock()
            err = io.StringIO()
            with (
                patch.object(run_mod, "run_streamed", return_value=1),
                patch("teatree.config.load_config", return_value=mock_config),
                pytest.raises(SystemExit) as exc_info,
            ):
                call_command("run", "backend", path=str(wt_dir), stderr=err)

            assert exc_info.value.code == 1
            assert "exit 1" in err.getvalue()


class TestRunTaskSpawnBinding(TestCase):
    """The spawn is bound to the resolved worktree, and an unreachable runner names its fix."""

    @staticmethod
    def _register(wt_dir: Path) -> None:
        ticket = Ticket.objects.create(overlay="test")
        Worktree.objects.create(
            overlay="test",
            ticket=ticket,
            repo_path="/tmp/backend",
            branch="feature",
            extra={"worktree_path": str(wt_dir)},
        )

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_tests_spawn_cwd_is_the_resolved_worktree(self) -> None:
        """Measured: `--path <worktree>` spawned in the main clone, reporting its rootdir."""
        with tempfile.TemporaryDirectory() as tmp:
            wt_dir = Path(tmp) / "backend"
            wt_dir.mkdir()
            self._register(wt_dir)

            mock_run = _popen_mock()
            with patch.object(utils_run_mod, "Popen", mock_run):
                call_command("run", "tests", path=str(wt_dir))

            assert mock_run.call_args.kwargs["cwd"] == str(wt_dir)

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_lint_spawn_cwd_is_the_resolved_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt_dir = Path(tmp) / "backend"
            wt_dir.mkdir()
            self._register(wt_dir)

            mock_run = _popen_mock()
            with patch.object(utils_run_mod, "Popen", mock_run):
                call_command("run", "lint", path=str(wt_dir))

            assert mock_run.call_args.kwargs["cwd"] == str(wt_dir)

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_reports_the_runner_configuration_it_spawned(self) -> None:
        """A reviewer comparing a local run against CI needs the argv and the tree it ran in."""
        with tempfile.TemporaryDirectory() as tmp:
            wt_dir = Path(tmp) / "backend"
            wt_dir.mkdir()
            self._register(wt_dir)

            err = io.StringIO()
            with patch.object(utils_run_mod, "Popen", _popen_mock()):
                call_command("run", "tests", path=str(wt_dir), stderr=err)

            printed = err.getvalue()
            assert "echo tests /tmp/backend" in printed
            assert str(wt_dir) in printed

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_unspawnable_runner_names_the_provisioning_fix(self) -> None:
        """The bare `Failed to spawn` is what pushed reviewers off the sanctioned CLI."""
        with tempfile.TemporaryDirectory() as tmp:
            wt_dir = Path(tmp) / "backend"
            wt_dir.mkdir()
            self._register(wt_dir)

            err = io.StringIO()
            with (
                patch.object(
                    utils_run_mod,
                    "Popen",
                    _popen_mock(returncode=2, stderr="error: Failed to spawn: `pytest`\n"),
                ),
                pytest.raises(SystemExit) as exc_info,
            ):
                call_command("run", "tests", path=str(wt_dir), stderr=err)

            assert exc_info.value.code == 1
            printed = err.getvalue()
            assert "worktree provision --path" in printed
            assert str(wt_dir) in printed

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_absent_runner_binary_is_a_hint_not_a_traceback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt_dir = Path(tmp) / "backend"
            wt_dir.mkdir()
            self._register(wt_dir)

            err = io.StringIO()
            with (
                patch.object(utils_run_mod, "Popen", MagicMock(side_effect=FileNotFoundError("echo"))),
                pytest.raises(SystemExit) as exc_info,
            ):
                call_command("run", "tests", path=str(wt_dir), stderr=err)

            assert exc_info.value.code == 1
            assert "worktree provision --path" in err.getvalue()

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_a_suite_that_ran_and_failed_keeps_the_plain_message(self) -> None:
        """Mislabelling a real test failure as a provisioning gap would send the caller nowhere."""
        with tempfile.TemporaryDirectory() as tmp:
            wt_dir = Path(tmp) / "backend"
            wt_dir.mkdir()
            self._register(wt_dir)

            err = io.StringIO()
            with (
                patch.object(utils_run_mod, "Popen", _popen_mock(returncode=1, stderr="1 failed\n")),
                pytest.raises(SystemExit) as exc_info,
            ):
                call_command("run", "tests", path=str(wt_dir), stderr=err)

            assert exc_info.value.code == 1
            printed = err.getvalue()
            assert "Tests failed (exit 1)." in printed
            assert "worktree provision --path" not in printed

    @_patch_overlays(FULL_OVERLAY)
    @override_settings(**SETTINGS)
    def test_a_suite_that_merely_prints_the_phrase_is_not_a_provisioning_gap(self) -> None:
        """This repo's own tests carry the phrase, so the marker is anchored on uv's `error:`."""
        with tempfile.TemporaryDirectory() as tmp:
            wt_dir = Path(tmp) / "backend"
            wt_dir.mkdir()
            self._register(wt_dir)

            err = io.StringIO()
            with (
                patch.object(
                    utils_run_mod,
                    "Popen",
                    _popen_mock(returncode=1, stderr="E       assert 'Failed to spawn' in printed\n"),
                ),
                pytest.raises(SystemExit),
            ):
                call_command("run", "tests", path=str(wt_dir), stderr=err)

            printed = err.getvalue()
            assert "Tests failed (exit 1)." in printed
            assert "worktree provision --path" not in printed
