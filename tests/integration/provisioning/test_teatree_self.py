"""Real-provisioning integration test for the bundled teatree overlay.

Two concurrent real git worktrees, each running one real DB-touching test
(as its own ``pytest`` subprocess that does NOT boot Django) and then
booting a real Django ``runserver`` on a distinct OS-assigned port, asserted
reachable via :func:`teatree.core.worktree.readiness.run_probes`. No docker — runs in
normal CI. The two servers get distinct ports (never hardcode 8000) and are
asserted alive at the same instant, proving the concurrency is genuine and
not serialized — a load-free correctness check rather than a wall-clock
budget. ``@pytest.mark.timeout`` on the class is the hang guard.

The DB-touching probe is :func:`test_db_roundtrip` in this module: each
worktree's subprocess runs it by node id, exercising a real Django ORM
round-trip against the test database.
"""

import sys
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
from django.db import connections
from django.test import TestCase

from teatree.core.models import Ticket
from teatree.core.overlay import OverlayBase
from teatree.core.worktree.readiness import HTTPProbeSpec, Probe, http_probe
from tests._core_test_overlay import TeatreeOverlay
from tests._core_test_overlay import _repo_root as teatree_repo_root
from tests._database_url import database_url_of
from tests.pg_engine.databases import TEST_DB_URL_ENV

from ._base import ProvisionedWorktree, ProvisioningIntegrationBase, free_tcp_port

_SELF_SETTINGS = "tests.integration.provisioning._self_settings"
_MODULE_PATH = f"{__name__.replace('.', '/')}.py"
_DB_TEST_NODEID = f"{_MODULE_PATH}::DbRoundtripTests::test_db_roundtrip"


class DbRoundtripTests(TestCase):
    """The DB-touching test each worktree's subprocess runs by node id.

    A real Django ORM round-trip against the test database — it must not boot
    a server, so server reachability stays a separate, later assertion.
    """

    def test_db_roundtrip(self) -> None:
        ticket = Ticket.objects.create(overlay="t3-teatree", issue_url="https://example.com/prov-self")
        assert Ticket.objects.filter(pk=ticket.pk).exists()


@pytest.mark.integration
@pytest.mark.timeout(300)
class TestTeatreeSelfProvisioning(ProvisioningIntegrationBase):
    CONCURRENT_WORKTREES = 2

    def overlay(self) -> OverlayBase:
        return TeatreeOverlay()

    def workspace_repos(self) -> list[str]:
        return [f"teatree-wt-{i}" for i in range(self.CONCURRENT_WORKTREES)]

    def concurrency(self) -> int:
        return self.CONCURRENT_WORKTREES

    def db_touch_test_command(self, wt: ProvisionedWorktree) -> Sequence[str]:
        return [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "addopts=",
            "--ds=tests.django_settings",
            "-p",
            "no:randomly",
            "-p",
            "no:tach",
            "-p",
            "no:cacheprovider",
            "-p",
            "tests.pg_engine.untimed_setup",
            "--no-cov",
            "-q",
            _DB_TEST_NODEID,
        ]

    @staticmethod
    def db_test_env(wt: ProvisionedWorktree) -> dict[str, str]:
        """A database name of its own per worktree: the concurrent runs would otherwise race to create one."""
        settings = connections["default"].settings_dict
        return {TEST_DB_URL_ENV: database_url_of(settings, f"{settings['NAME']}_{wt.repo.replace('-', '_')}")}

    def readiness_probes(self, wt: ProvisionedWorktree) -> list[Probe]:
        port = wt.ports["backend"]
        return [
            http_probe(
                name=f"{wt.repo}-routing",
                description="Django runserver is up and routing — the login page answers 200",
                spec=HTTPProbeSpec(
                    url=f"http://127.0.0.1:{port}/login/",
                    expected_status=200,
                    retries=6,
                    timeout_seconds=2.0,
                ),
            ),
        ]

    def _start(self, wt: ProvisionedWorktree) -> None:
        port = free_tcp_port()
        wt.ports["backend"] = port
        repo_root = teatree_repo_root()
        server = self._spawn_server(
            [
                sys.executable,
                str(repo_root / "manage.py"),
                "runserver",
                f"127.0.0.1:{port}",
                "--noreload",
                "--skip-checks",
            ],
            cwd=repo_root,
            env_overrides={
                "DJANGO_SETTINGS_MODULE": _SELF_SETTINGS,
                TEST_DB_URL_ENV: database_url_of(connections["default"].settings_dict),
            },
        )
        wt.servers.append(server)

    @pytest.mark.usefixtures("django_db_setup")
    def test_two_worktrees_provision_serve_concurrently(
        self,
        provisioning_root: tuple[Path, Callable[[Callable[[], None]], None]],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        root, register_finalizer = provisioning_root
        worktrees = self.provision_all(root, register_finalizer)
        assert len(worktrees) == self.CONCURRENT_WORKTREES

        monkeypatch.setenv("DJANGO_SETTINGS_MODULE", "teatree.settings")
        self.run_concurrently(worktrees)

        ports = {wt.ports["backend"] for wt in worktrees}
        assert len(ports) == self.CONCURRENT_WORKTREES, "worktrees must bind distinct ports"
        assert 8000 not in ports, "port must be OS-assigned, never the hardcoded default"
        self.assert_concurrently_alive(worktrees)
