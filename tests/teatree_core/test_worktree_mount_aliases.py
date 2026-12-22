from collections.abc import Iterator
from pathlib import Path
from unittest import mock

import pytest

from teatree import mount_identity
from teatree.core.intake.resolve import resolve_worktree
from teatree.core.models import Ticket, Worktree
from teatree.core.worktree.worktree_paths import _candidate_paths, paths_match
from teatree.core.worktree.worktree_roots import worktrees_outside_the_canonical_root


@pytest.fixture
def binds(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Path, Path]]:
    """One filesystem bound at ``host`` and its ``ws`` subdirectory bound again at ``container``."""
    host, container = tmp_path / "host", tmp_path / "container" / "ws"
    container.mkdir(parents=True)
    table = tmp_path / "mountinfo"
    table.write_text(
        f"1 0 0:30 / / rw - overlay overlay rw\n"
        f"2 1 0:99 /src {host} rw - fakeowner x rw\n"
        f"3 1 0:99 /src/ws {container} rw - fakeowner x rw\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(mount_identity, "_MOUNTINFO", table)
    return host / "ws", container


def _register(path: Path, branch: str) -> Worktree:
    ticket = Ticket.objects.create(issue_url=f"https://example.invalid/org/repo/issues/{branch}")
    return Worktree.objects.create(
        ticket=ticket, overlay="", repo_path="org/repo", branch=branch, extra={"worktree_path": str(path)}
    )


@pytest.mark.django_db
class TestAWorktreeIsFoundByEitherOfItsPaths:
    def test_the_container_path_resolves_the_row_stored_under_the_host_path(self, binds: tuple[Path, Path]) -> None:
        host, container = binds
        checkout = container / "t3-teatree" / "5-ticket" / "repo"
        checkout.mkdir(parents=True)
        row = _register(host / "t3-teatree" / "5-ticket" / "repo", branch="5-ticket")
        counts = (Worktree.objects.count(), Ticket.objects.count())

        assert resolve_worktree(str(checkout)).pk == row.pk
        assert (Worktree.objects.count(), Ticket.objects.count()) == counts

    def test_the_two_paths_of_one_directory_match(self, binds: tuple[Path, Path]) -> None:
        host, container = binds

        assert paths_match(host / "t3-teatree" / "a", container / "t3-teatree" / "a")
        assert not paths_match(host / "t3-teatree" / "a", container / "t3-teatree" / "b")

    def test_without_a_mount_table_the_candidates_are_unchanged(self, binds: tuple[Path, Path]) -> None:
        _, container = binds
        mount_identity._MOUNTINFO.unlink()

        assert _candidate_paths(str(container)) == [str(container)]


@pytest.mark.django_db
class TestAHostFormRowUnderTheCanonicalRootIsNotOutsideIt:
    def test_only_the_genuinely_outside_row_is_reported(self, binds: tuple[Path, Path], tmp_path: Path) -> None:
        host, container = binds
        _register(host / "t3-teatree" / "5-ticket" / "repo", branch="alias")
        outside = _register(tmp_path / "elsewhere" / "repo", branch="outside")

        with mock.patch("teatree.core.worktree.worktree_roots.worktree_root", return_value=container / "t3-teatree"):
            assert [row.pk for row in worktrees_outside_the_canonical_root()] == [outside.pk]
