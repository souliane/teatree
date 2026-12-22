import fcntl
import json
import os
import subprocess
import sys
import time
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from pathlib import Path
from threading import Barrier
from unittest.mock import Mock, patch

import pytest

from teatree.cleanup_proof import listing_cache, live_remote
from teatree.cleanup_proof.listing_cache import ListingCache
from teatree.core.overlay_loader import get_overlay
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.started_tickets.stranded import READ_ATTEMPTS, Checkout, Unpushed, Unreadable
from teatree.utils import run
from teatree.utils.git_network_budget import GIT_NETWORK_CALLS_SETTING, GitNetworkBudget
from teatree.utils.run import CommandFailedError
from tests._stranded_fixtures import BRANCH, Slot, git


@pytest.fixture
def slot(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Slot:
    monkeypatch.setenv("T3_DATA_DIR", str(tmp_path / "data"))
    return Slot.build(tmp_path)


@pytest.fixture
def clock() -> Iterator[Mock]:
    with patch.object(time, "time", return_value=1000.0) as clock:
        yield clock


@pytest.fixture
def asks() -> Iterator[Mock]:
    with patch.object(live_remote, "run_with_status", wraps=live_remote.run_with_status) as asks:
        yield asks


def clone_of(slot: Slot, root: Path, name: str, remote: str = "mirror") -> Path:
    path = root / name
    git("clone", "-q", "-o", remote, "-b", BRANCH, str(slot.origin), str(path), cwd=root)
    return path


def cache_file(slot: Slot, url: Path | str | None = None) -> Path:
    destination = url or slot.origin
    digest = sha256((str(destination.resolve()) if isinstance(destination, Path) else destination).encode()).hexdigest()
    return Path(os.environ["T3_DATA_DIR"]) / "live-remote" / f"{digest}.json"


def test_clones_share_tips_with_their_own_remote_names(slot: Slot, tmp_path: Path, asks: Mock) -> None:
    other = clone_of(slot, tmp_path, "other")

    first = live_remote.read_live_remote(str(slot.path), max_age=120)
    second = live_remote.read_live_remote(str(other), max_age=120)

    assert first.tips == second.tips == frozenset({slot.origin_head})
    assert first.heads[f"origin/{BRANCH}"] == second.heads[f"mirror/{BRANCH}"] == slot.origin_head
    assert all(name.startswith("mirror/") for name in second.heads)
    assert asks.call_count == 1


def test_a_new_process_reuses_the_listing(slot: Slot, asks: Mock) -> None:
    first = live_remote.read_live_remote(str(slot.path), max_age=120)
    program = """
import json
import sys
from unittest.mock import patch
import django
from teatree.cleanup_proof import live_remote
django.setup()
with patch.object(live_remote, 'run_with_status', wraps=live_remote.run_with_status) as asks:
    live = live_remote.read_live_remote(sys.argv[1], max_age=120)
    print(json.dumps({'tips': sorted(live.tips), 'asks': asks.call_count}))
"""

    result = subprocess.run(
        [sys.executable, "-c", program, str(slot.path)],
        env={**os.environ, "DJANGO_SETTINGS_MODULE": "teatree.settings"},
        check=True,
        capture_output=True,
        text=True,
    )

    assert json.loads(result.stdout) == {"tips": sorted(first.tips), "asks": 0}
    assert asks.call_count == 1


def test_live_reads_refresh_the_listing_and_expiry_asks_again(slot: Slot, clock: Mock, asks: Mock) -> None:
    first = live_remote.read_live_remote(str(slot.path), max_age=120)
    git("push", "-q", "origin", BRANCH, cwd=slot.path)
    clock.return_value = 1060.0

    assert live_remote.read_live_remote(str(slot.path), max_age=120) == first
    refreshed = live_remote.read_live_remote(str(slot.path), max_age=0)
    assert slot.local_head in refreshed.tips
    assert asks.call_count == 2
    clock.return_value = 1179.0
    assert live_remote.read_live_remote(str(slot.path), max_age=120) == refreshed
    assert asks.call_count == 2
    clock.return_value = 1180.0
    assert live_remote.read_live_remote(str(slot.path), max_age=120) == refreshed
    assert asks.call_count == 3
    live_remote.read_live_remote(str(slot.path), max_age=0)
    assert asks.call_count == 4


@pytest.mark.parametrize("userinfo", ["", "cache-user:cache-password@"])
def test_failed_listings_are_shared_for_twenty_seconds_without_paths(
    slot: Slot, tmp_path: Path, clock: Mock, asks: Mock, userinfo: str
) -> None:
    other = clone_of(slot, tmp_path, "other")
    missing = f"https://{userinfo}127.0.0.1:1/gone.git"
    for path in (slot.path, other):
        git("remote", "add", "gone", str(missing), cwd=path)

    first = live_remote.read_live_remote(str(slot.path), max_age=120)
    clock.return_value = 1019.0
    assert live_remote.read_live_remote(str(other), max_age=120).tips == first.tips
    assert asks.call_count == 2
    clock.return_value = 1020.0
    assert live_remote.read_live_remote(str(other), max_age=120).tips == first.tips
    assert asks.call_count == 3
    assert first.failure == ""
    for url in (slot.origin, missing):
        stored = cache_file(slot, url)
        assert "cache-user" not in stored.read_text()
        assert "cache-password" not in stored.read_text()
        assert str(slot.path) not in stored.read_text()
        assert str(other) not in stored.read_text()
        assert stored.stat().st_mode & 0o777 == 0o600
    assert cache_file(slot).parent.stat().st_mode & 0o777 == 0o700
    assert json.loads(cache_file(slot, missing).read_text())["failure"]


@pytest.mark.parametrize(
    "contents",
    [
        "{",
        "[]",
        '{"at": 1001, "lines": [], "failure": ""}',
        '{"at": true, "lines": [], "failure": ""}',
        '{"at": "1000", "lines": [], "failure": ""}',
        '{"at": 1000, "lines": [1], "failure": ""}',
        '{"at": 1000, "lines": [], "failure": null}',
        '{"at": NaN, "lines": [], "failure": ""}',
        '{"at": -1e999, "lines": [], "failure": ""}',
    ],
)
def test_invalid_listings_are_asked_again(slot: Slot, clock: Mock, asks: Mock, contents: str) -> None:
    stored = cache_file(slot)
    stored.parent.mkdir(parents=True)
    stored.write_text(contents)

    live = live_remote.read_live_remote(str(slot.path), max_age=120)

    assert slot.origin_head in live.tips
    assert asks.call_count == 1


@pytest.mark.parametrize("state", ["unreadable", "directory", "invalid-encoding"])
def test_unreadable_listings_are_a_miss(slot: Slot, asks: Mock, state: str) -> None:
    stored = cache_file(slot)
    stored.parent.mkdir(parents=True)
    if state == "directory":
        stored.mkdir()
    elif state == "invalid-encoding":
        stored.write_bytes(b"\xff")
    else:
        stored.write_text('{"at": 0, "lines": [], "failure": ""}')
        stored.chmod(0)

    assert slot.origin_head in live_remote.read_live_remote(str(slot.path), max_age=120).tips
    assert asks.call_count == 1


def test_failure_reuse_respects_a_shorter_requested_age(slot: Slot, clock: Mock, asks: Mock) -> None:
    git("remote", "set-url", "origin", "https://127.0.0.1:1/gone.git", cwd=slot.path)
    assert live_remote.read_live_remote(str(slot.path), max_age=10).failure
    clock.return_value = 1009.0
    assert live_remote.read_live_remote(str(slot.path), max_age=10).failure
    assert asks.call_count == 1
    clock.return_value = 1010.0
    assert live_remote.read_live_remote(str(slot.path), max_age=10).failure
    assert asks.call_count == 2


def test_three_published_checkouts_share_one_listing_per_sweep(
    slot: Slot, tmp_path: Path, clock: Mock, asks: Mock
) -> None:
    git("push", "-q", "origin", BRANCH, cwd=slot.path)
    paths = [slot.path, clone_of(slot, tmp_path, "two"), clone_of(slot, tmp_path, "three")]

    for now, count in ((1000.0, 1), (1060.0, 1), (1120.0, 1), (1299.0, 1), (1300.0, 2)):
        clock.return_value = now
        assert [Checkout(path, BRANCH).reading() for path in paths] == [None, None, None]
        assert asks.call_count == count


def test_unpushed_commits_get_one_confirming_live_read(slot: Slot, asks: Mock) -> None:
    reading = Checkout(slot.path, BRANCH).reading()

    assert isinstance(reading, Unpushed)
    assert reading.sha == slot.local_head
    assert len(reading.commits) == 1
    assert asks.call_count == 2


def test_a_push_after_the_cached_listing_is_published(slot: Slot, asks: Mock) -> None:
    live_remote.read_live_remote(str(slot.path), max_age=120)
    git("push", "-q", "origin", BRANCH, cwd=slot.path)
    asks.reset_mock()

    assert Checkout(slot.path, BRANCH).reading() is None
    assert asks.call_count == 1


def test_a_failed_read_has_no_confirmation(slot: Slot, tmp_path: Path, clock: Mock, asks: Mock) -> None:
    other = clone_of(slot, tmp_path, "other")
    for path, remote in ((slot.path, "origin"), (other, "mirror")):
        git("remote", "set-url", remote, "https://127.0.0.1:1/gone.git", cwd=path)

    reading = Checkout(slot.path, BRANCH).reading()

    assert isinstance(reading, Unreadable)
    assert "no remote answered" in reading.failure
    assert f"after {READ_ATTEMPTS} tries" in reading.failure
    assert isinstance(Checkout(other, BRANCH).reading(), Unreadable)
    assert asks.call_count == 1
    clock.return_value = 1020.0
    assert isinstance(Checkout(other, BRANCH).reading(), Unreadable)
    assert asks.call_count == 2


def test_sweep_listing_window_uses_the_overlay_setting(slot: Slot, clock: Mock, asks: Mock) -> None:
    git("push", "-q", "origin", BRANCH, cwd=slot.path)
    with patch.object(get_overlay(FACTORY_OVERLAY).config, "sweep_listing_reuse_seconds", 45.0):
        assert Checkout(slot.path, BRANCH).reading() is None
        clock.return_value = 1045.0
        assert Checkout(slot.path, BRANCH).reading() is None
    assert asks.call_count == 2


def test_concurrent_checkouts_share_one_listing(slot: Slot, tmp_path: Path, asks: Mock) -> None:
    other = clone_of(slot, tmp_path, "other")
    start = Barrier(2, timeout=10)

    def read(path: Path) -> live_remote.LiveRemote:
        start.wait()
        return live_remote.read_live_remote(str(path), max_age=120)

    with ThreadPoolExecutor(max_workers=2) as workers:
        answers = list(workers.map(read, (slot.path, other)))

    assert answers[0].tips == answers[1].tips == frozenset({slot.origin_head})
    assert asks.call_count == 1


def test_an_unwritable_cache_still_reads_the_remote(slot: Slot, asks: Mock) -> None:
    directory = cache_file(slot).parent
    directory.parent.mkdir(parents=True, exist_ok=True)
    directory.write_text("no cache directory can be made here")

    assert slot.origin_head in live_remote.read_live_remote(str(slot.path), max_age=120).tips
    assert asks.call_count == 1


def relative_remote(root: Path, name: str, *, source: Path | None = None) -> Path:
    base = root / name
    base.mkdir()
    git("init", "-q", "--bare", "-b", "main", str(base / "remote.git"), cwd=base)
    if source is None:
        git("init", "-q", "-b", "main", str(base / "checkout"), cwd=base)
        git("commit", "-q", "--allow-empty", "-m", "base", cwd=base / "checkout")
        git("remote", "add", "origin", "../remote.git", cwd=base / "checkout")
        git("push", "-q", "origin", "main", cwd=base / "checkout")
    else:
        git("clone", "-q", str(source), str(base / "checkout"), cwd=base)
        git("remote", "set-url", "origin", "../remote.git", cwd=base / "checkout")
    return base / "checkout"


def test_checkouts_with_the_same_relative_remote_but_different_repositories_do_not_share_a_listing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, asks: Mock
) -> None:
    monkeypatch.setenv("T3_DATA_DIR", str(tmp_path / "data"))
    published = relative_remote(tmp_path, "a")
    unpublished = relative_remote(tmp_path, "b", source=published)
    commit = git("rev-parse", "HEAD", cwd=published)

    assert commit in live_remote.read_live_remote(str(published), max_age=120).tips
    assert commit not in live_remote.read_live_remote(str(unpublished), max_age=120).tips
    assert asks.call_count == 2


def test_a_remembered_failure_keeps_the_cause_but_not_the_address(slot: Slot, clock: Mock) -> None:
    address = "https://cache-user:cache-password@127.0.0.1:1/gone.git"
    git("remote", "set-url", "origin", address, cwd=slot.path)

    with patch.object(live_remote, "run_with_status", wraps=live_remote.run_with_status) as asked:
        first = live_remote.read_live_remote(str(slot.path), max_age=120)
        clock.return_value = 1005.0
        second = live_remote.read_live_remote(str(slot.path), max_age=120)

    assert asked.call_count == 1
    assert "gone.git" in first.failure
    assert "cache-password" not in first.failure
    for text in (second.failure, cache_file(slot, address).read_text()):
        assert "Failed to connect" in text
        assert "gone.git" not in text
        assert "cache-password" not in text


def hold_lock_of(slot: Slot) -> int:
    cache = ListingCache.for_url(str(slot.origin.resolve()))
    cache.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    holder = os.open(cache.path.with_suffix(".lock"), os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(holder, fcntl.LOCK_EX)
    return holder


def test_a_held_lock_delays_a_read_only_for_the_wait_bound(
    slot: Slot, monkeypatch: pytest.MonkeyPatch, asks: Mock
) -> None:
    monkeypatch.setattr(listing_cache, "LOCK_WAIT_SECONDS", 0.2)
    holder = hold_lock_of(slot)
    try:
        started = time.monotonic()
        live = live_remote.read_live_remote(str(slot.path), max_age=120)
        waited = time.monotonic() - started
    finally:
        os.close(holder)

    assert slot.origin_head in live.tips
    assert 0.2 <= waited < 5
    assert asks.call_count == 1


def test_a_live_read_does_not_wait_for_a_held_lock(slot: Slot, asks: Mock) -> None:
    holder = hold_lock_of(slot)
    try:
        started = time.monotonic()
        live = live_remote.read_live_remote(str(slot.path), max_age=0)
        waited = time.monotonic() - started
    finally:
        os.close(holder)

    assert slot.origin_head in live.tips
    assert waited < listing_cache.LOCK_WAIT_SECONDS
    assert asks.call_count == 1


def tick_budget(monkeypatch: pytest.MonkeyPatch, calls: int) -> None:
    monkeypatch.setenv("T3_LOOPS_TICK_SUBPROCESS", "1")
    monkeypatch.setenv(GIT_NETWORK_CALLS_SETTING, str(calls))
    monkeypatch.setattr(run, "git_network_budget", GitNetworkBudget())


def test_a_read_the_tick_budget_refused_is_unreadable_never_published(
    slot: Slot, monkeypatch: pytest.MonkeyPatch
) -> None:
    tick_budget(monkeypatch, 1)
    run.run_checked(["git", "-C", str(slot.path), "ls-remote", "origin"])

    with patch("teatree.started_tickets.stranded.time") as clock:
        reading = Checkout(slot.path, BRANCH).reading()

    assert isinstance(reading, Unreadable)
    assert "budget" in reading.failure
    clock.sleep.assert_not_called()


def test_a_budget_refusal_of_one_remote_is_not_the_silence_of_a_remote(
    slot: Slot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    second = tmp_path / "second.git"
    git("clone", "-q", "--bare", str(slot.origin), str(second), cwd=tmp_path)
    git("remote", "add", "second", str(second), cwd=slot.path)
    tick_budget(monkeypatch, 1)

    live = live_remote.read_live_remote(str(slot.path), max_age=0.0)

    assert "git network budget" in live.failure
    assert not live.tips


def test_tips_the_refused_fetch_could_not_bring_are_an_unreadable_comparison_not_unpushed_work(
    slot: Slot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = clone_of(slot, tmp_path, "other", remote="origin")
    (other / "later.txt").write_text("later\n")
    git("add", "later.txt", cwd=other)
    git("commit", "-q", "-m", "published by someone else", cwd=other)
    git("push", "-q", "origin", BRANCH, cwd=other)
    live = live_remote.read_live_remote(str(slot.path), max_age=0.0)
    tick_budget(monkeypatch, 0)

    with pytest.raises(CommandFailedError, match=r"could not be fetched.*git network budget of this tick is spent"):
        live_remote.commits_on_no_live_ref(str(slot.path), BRANCH, live)


def test_a_budget_refused_fetch_is_not_retried_by_the_stranded_work_read(
    slot: Slot, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    other = clone_of(slot, tmp_path, "other", remote="origin")
    (other / "later.txt").write_text("later\n")
    git("add", "later.txt", cwd=other)
    git("commit", "-q", "-m", "published by someone else", cwd=other)
    git("push", "-q", "origin", BRANCH, cwd=other)
    tick_budget(monkeypatch, 1)

    with patch("teatree.started_tickets.stranded.time") as clock:
        reading = Checkout(slot.path, BRANCH).reading()

    assert isinstance(reading, Unreadable)
    assert "git network budget" in reading.failure
    clock.sleep.assert_not_called()


def test_a_budget_refusal_does_not_replace_a_valid_shared_listing(
    slot: Slot, asks: Mock, monkeypatch: pytest.MonkeyPatch
) -> None:
    warm = live_remote.read_live_remote(str(slot.path), max_age=300)
    tick_budget(monkeypatch, 0)
    assert "git network budget" in live_remote.read_live_remote(str(slot.path), max_age=0.0).failure
    monkeypatch.delenv("T3_LOOPS_TICK_SUBPROCESS")
    asks.reset_mock()

    again = live_remote.read_live_remote(str(slot.path), max_age=300)

    assert (again.tips, again.failure) == (warm.tips, "")
    assert asks.call_count == 0
