"""The core GitLab transport and probes ask ``connectors.forge_pool_client`` and ``connectors.branch_index``."""

import json
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpcore
import pytest
from django.core.exceptions import ImproperlyConfigured
from django.test import TestCase

from teatree.backends import forge_pool
from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.core.forge_pr_probe import PrProbe, find_open_pr_for_branch
from teatree.core.gates import orphan_guard
from teatree.core.overlay_loader import get_overlay
from teatree.core.worktree import worktree_done
from teatree.forge_client import forge_branch_index
from teatree.forge_client.forge_branch_index import scope
from teatree.forge_client.pool.pool import ForgePool
from teatree.seam_default.credentials import FACTORY_OVERLAY
from tests._cleanup_proof_kit import Repo, run_git
from tests._forge_pool_kit import FakeClock, StubBackend

TOKEN = "test-token"
PRIVATE = "10.0.0.1"
LISTING = b"/merge_requests?"


def resolve_one(_host: str, port: int) -> list[tuple]:
    return [(2, 1, 6, "", (PRIVATE, port))]


def pooled(backend: StubBackend, monkeypatch: pytest.MonkeyPatch) -> None:
    clock = FakeClock()
    monkeypatch.setattr(
        ForgePool, "_shared", ForgePool(inner=backend, resolve=resolve_one, clock=clock, sleep=clock.sleep)
    )
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", lambda _, *a, **k: backend.connect_tcp(*a, **k))


@pytest.fixture
def without_connectors(monkeypatch: pytest.MonkeyPatch) -> Callable[[str], None]:
    connectors = get_overlay(FACTORY_OVERLAY)
    return lambda attribute: monkeypatch.setattr(connectors, attribute, None)


@pytest.fixture
def indexed_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Repo, StubBackend]:
    repo = Repo("project", tmp_path, tmp_path / "workspace")
    run_git(repo.clone, "remote", "set-url", "origin", "https://gitlab.forge.test/group/project.git")
    backend = StubBackend(
        responses={
            b"/projects/group%2Fproject ": b'{"id":1,"path_with_namespace":"group/project","path":"project"}',
            LISTING: json.dumps([{"source_branch": "feature/a", "web_url": "https://forge.test/mr/1"}]).encode(),
        }
    )
    pooled(backend, monkeypatch)
    host = GitLabCodeHost(client=GitLabAPI(token=TOKEN, base_url="https://gitlab.forge.test/api/v4"))
    monkeypatch.setattr("teatree.core.backend_factory.code_host_for_repo_from_overlay", lambda *a, **k: host)
    return repo, backend


def listings_and_per_branch_reads(backend: StubBackend) -> tuple[int, int]:
    reads = [line for line in backend.request_lines if LISTING in line]
    per_branch = sum(b"source_branch=" in line for line in reads)
    return len(reads) - per_branch, per_branch


def test_without_the_hook_core_keeps_its_own_session(without_connectors: Callable[[str], None]) -> None:
    without_connectors("forge_pool_client")
    connections = MagicMock()

    with patch.object(forge_pool, "forge_connections", lambda: connections):
        assert forge_pool.client_for_url("https://forge.test/x") is connections.session_for.return_value


def test_a_scoped_probe_reads_one_open_list_and_not_each_branch(indexed_repo: tuple[Repo, StubBackend]) -> None:
    repo, backend = indexed_repo

    with scope():
        probes = [find_open_pr_for_branch(repo.clone, branch) for branch in ("feature/a", "feature/b")]

    assert [probe.is_found for probe in probes] == [True, False]
    assert listings_and_per_branch_reads(backend) == (1, 0)


def test_without_the_hook_a_probe_reads_each_branch_whatever_scope_is_open(
    indexed_repo: tuple[Repo, StubBackend], without_connectors: Callable[[str], None]
) -> None:
    repo, backend = indexed_repo
    without_connectors("branch_index")

    with scope():
        for branch in ("feature/a", "feature/b"):
            find_open_pr_for_branch(repo.clone, branch)

    assert listings_and_per_branch_reads(backend) == (0, 2)


def unknown_branch_warnings(repo: Repo, backend: StubBackend, caplog: pytest.LogCaptureFixture) -> list[str]:
    (repo.clone / "unique.txt").write_text("ahead")
    run_git(repo.clone, "add", "unique.txt")
    run_git(repo.clone, "commit", "-q", "-m", "unique branch work")
    backend.responses[LISTING] = b"{}"
    with scope() as index:
        assert index.open_pr(repo.clone, "absent").is_unknown
        caplog.clear()
        with patch.object(orphan_guard, "find_open_pr_for_branch", return_value=PrProbe.unknown()):
            orphan_guard.classify_branch(str(repo.clone), "main")
    return [r.getMessage() for r in caplog.records if r.name == "teatree.core.gates.orphan_guard"]


def test_an_unknown_the_index_already_warned_about_is_not_warned_again_per_branch(
    indexed_repo: tuple[Repo, StubBackend], caplog: pytest.LogCaptureFixture
) -> None:
    assert unknown_branch_warnings(*indexed_repo, caplog) == []


def test_without_the_hook_an_unknown_is_warned_per_branch(
    indexed_repo: tuple[Repo, StubBackend], caplog: pytest.LogCaptureFixture, without_connectors: Callable[[str], None]
) -> None:
    without_connectors("branch_index")

    warnings = unknown_branch_warnings(*indexed_repo, caplog)

    assert len(warnings) == 1
    assert "could not read" in warnings[0]


class ScanScopeCase(TestCase):
    def scope_seen_by(self, owner: object, name: str, run: Callable[[], object]) -> list[bool]:
        seen: list[bool] = []

        @contextmanager
        def record(*_args: object, **_kwargs: object) -> Iterator[None]:
            seen.append(forge_branch_index.current() is not None)
            yield

        def record_call(*_args: object, **_kwargs: object) -> None:
            seen.append(forge_branch_index.current() is not None)

        with patch.object(owner, name, record if name == "branch_scan_scope" else record_call):
            run()
        assert forge_branch_index.current() is None
        return seen

    def orphan_scan(self) -> list[bool]:
        return self.scope_seen_by(
            orphan_guard,
            "branch_scan_scope",
            lambda: orphan_guard.find_orphans_in_workspace(rows=orphan_guard.Worktree.objects.none()),
        )

    def done_worktree_sweep(self) -> list[bool]:
        return self.scope_seen_by(
            worktree_done,
            "reset_forge_probe_cache",
            lambda: worktree_done.reap_done_worktrees_detailed(Path("/nonexistent"), dry_run=True),
        )


class TestWithoutTheHookTheScansOpenNoIndex(ScanScopeCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(get_overlay(FACTORY_OVERLAY), "branch_index", None))

    def test_the_orphan_scan_runs_without_an_index(self) -> None:
        assert self.orphan_scan() == [False]

    def test_the_done_worktree_sweep_runs_without_an_index(self) -> None:
        assert self.done_worktree_sweep() == [False]


def test_core_keeps_its_own_session_when_the_overlay_registry_cannot_be_read() -> None:
    connections = MagicMock()

    with (
        patch.object(forge_pool, "forge_connections", lambda: connections),
        patch("teatree.core.overlay_loader.get_all_overlays", side_effect=ImproperlyConfigured("broken")),
    ):
        assert forge_pool.client_for_url("https://forge.test/x") is connections.session_for.return_value
