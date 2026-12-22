import datetime as dt
import json
import os
import shutil
from collections.abc import Callable
from pathlib import Path
from unittest.mock import patch

import pytest

from teatree.loop.admit_budget import meta_path
from teatree.loop.tick_freshness import FRESHNESS_TTL_SECONDS, _write_tick_meta
from tests._cleanup_proof_kit import Repo

START = dt.datetime(2026, 11, 10, 8, 0, tzinfo=dt.UTC)

pytestmark = pytest.mark.django_db


@pytest.fixture
def repos(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Repo]:
    monkeypatch.delenv("FACTORY_SRC_DIR", raising=False)
    scene = {name: Repo(name, tmp_path, tmp_path / "workspace") for name in ("alpha", "beta")}
    for repo in scene.values():
        _fetched_at(repo, -3600)
    return scene


def _fetched_at(repo: Repo, seconds_after_start: int) -> None:
    moment = (START + dt.timedelta(seconds=seconds_after_start)).timestamp()
    os.utime(repo.clone / ".git" / "FETCH_HEAD", (moment, moment))


def _tick(sidecar: Path, repos: dict[str, Repo], seconds_after_start: int) -> dict[str, dict[str, object]]:
    tracked = {name: repo.clone for name, repo in repos.items()}
    with patch("teatree.loop.tick_freshness._repos_from_toml", return_value=tracked):
        _write_tick_meta(START + dt.timedelta(seconds=seconds_after_start), target=sidecar)
    return json.loads(meta_path(sidecar).read_text(encoding="utf-8"))["freshness"]


class TestTickFreshnessGitCalls:
    def test_a_tick_inside_the_ttl_asks_git_only_about_the_repo_fetched_since_the_last_one(
        self, tmp_path: Path, repos: dict[str, Repo], git_calls: Callable[[], list[str]]
    ) -> None:
        sidecar = tmp_path / "statusline.txt"
        before = _tick(sidecar, repos, 0)
        assert before["alpha"]["behind"] == 0
        repos["alpha"].advance_main()
        repos["alpha"].fetch()
        _fetched_at(repos["alpha"], 1)
        calls_before = len(git_calls())

        after = _tick(sidecar, repos, 2)

        assert after["alpha"]["behind"] == 1
        assert after["beta"] == before["beta"]
        assert len(git_calls()) == calls_before + 1

    def test_a_fetch_in_the_second_a_snapshot_was_taken_cannot_be_told_from_one_before_it(
        self, tmp_path: Path, repos: dict[str, Repo], git_calls: Callable[[], list[str]]
    ) -> None:
        sidecar = tmp_path / "statusline.txt"
        for repo in repos.values():
            _fetched_at(repo, 0)
        _tick(sidecar, repos, 0)
        calls_before = len(git_calls())

        _tick(sidecar, repos, 1)

        assert len(git_calls()) == calls_before + len(repos)

    def test_a_label_that_now_names_another_clone_is_recomputed(
        self, tmp_path: Path, repos: dict[str, Repo], git_calls: Callable[[], list[str]]
    ) -> None:
        sidecar = tmp_path / "statusline.txt"
        _tick(sidecar, repos, 0)
        calls_before = len(git_calls())

        with patch("teatree.loop.tick_freshness._repos_from_toml", return_value={"alpha": repos["beta"].clone}):
            _write_tick_meta(START + dt.timedelta(seconds=1), target=sidecar)

        freshness = json.loads(meta_path(sidecar).read_text(encoding="utf-8"))["freshness"]
        assert freshness["alpha"]["path"] == str(repos["beta"].clone)
        assert len(git_calls()) == calls_before + 1

    def test_a_repo_whose_git_directory_is_gone_drops_out_of_the_snapshot(
        self, tmp_path: Path, repos: dict[str, Repo]
    ) -> None:
        sidecar = tmp_path / "statusline.txt"
        _tick(sidecar, repos, 0)
        shutil.rmtree(repos["alpha"].clone / ".git")

        assert set(_tick(sidecar, repos, 1)) == {"beta"}

    def test_a_tick_past_the_ttl_recomputes_every_repo(
        self, tmp_path: Path, repos: dict[str, Repo], git_calls: Callable[[], list[str]]
    ) -> None:
        sidecar = tmp_path / "statusline.txt"
        _tick(sidecar, repos, 0)
        calls_before = len(git_calls())

        later = _tick(sidecar, repos, FRESHNESS_TTL_SECONDS)

        assert len(git_calls()) == calls_before + len(repos)
        assert {entry["checked_epoch"] for entry in later.values()} == {int(START.timestamp()) + FRESHNESS_TTL_SECONDS}

    def test_a_sidecar_from_before_the_cache_existed_is_recomputed(
        self, tmp_path: Path, repos: dict[str, Repo], git_calls: Callable[[], list[str]]
    ) -> None:
        sidecar = tmp_path / "statusline.txt"
        stale = {name: {"behind": 99, "fetch_epoch": 0, "path": str(repo.clone)} for name, repo in repos.items()}
        meta_path(sidecar).write_text(json.dumps({"freshness": stale}), encoding="utf-8")

        freshness = _tick(sidecar, repos, 0)

        assert len(git_calls()) == len(repos)
        assert {entry["behind"] for entry in freshness.values()} == {0}
