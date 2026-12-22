import datetime as dt
import io
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase
from django.utils import timezone

from teatree.core.models import Loop, LoopLease
from teatree.core.models.pull_main_clone_marker import PullMainCloneMarker
from teatree.core.runtime_host import KUBERNETES_HOST_VARIABLE
from teatree.loop.scanners import pull_main_clone, queued_task_freshness
from teatree.loops.timer_chains import compute_tick_deadline
from teatree.utils import run
from teatree.utils.git_network_budget import (
    DEFAULT_GIT_NETWORK_CALLS,
    GIT_NETWORK_CALLS_SETTING,
    GitNetworkBudget,
    spent_message,
)


@pytest.mark.parametrize("cadence", [60, 300, 900, 3599, None])
def test_frequent_tick_deadline_is_flat(cadence: int | None) -> None:
    assert compute_tick_deadline(Loop(name="budget", delay_seconds=cadence)) == pytest.approx(300.0)


@pytest.mark.parametrize("cadence", [3600, 7200, 86400])
def test_slow_loops_get_the_daily_allowance(cadence: int) -> None:
    assert compute_tick_deadline(Loop(name="budget", delay_seconds=cadence)) == pytest.approx(1800.0)


def test_daily_tick_deadline_is_preserved() -> None:
    assert compute_tick_deadline(Loop(name="daily", delay_seconds=86400, daily_at=dt.time(8))) == pytest.approx(1800.0)


@pytest.fixture
def git_checkout(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("T3_LOOPS_TICK_SUBPROCESS", raising=False)
    remote = tmp_path / "remote.git"
    checkout = tmp_path / "checkout"
    run.run_checked(["git", "init", "--bare", str(remote)])
    run.run_checked(["git", "clone", remote.as_uri(), str(checkout)])
    run.run_checked(
        [
            "git",
            "-C",
            str(checkout),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.test",
            "commit",
            "--allow-empty",
            "-m",
            "initial",
        ]
    )
    run.run_checked(["git", "-C", str(checkout), "push", "origin", "HEAD"])
    return checkout


@pytest.fixture
def tick_budget(git_checkout: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("T3_LOOPS_TICK_SUBPROCESS", "1")
    monkeypatch.setenv(GIT_NETWORK_CALLS_SETTING, "2")
    monkeypatch.setattr(run, "git_network_budget", GitNetworkBudget())


@pytest.mark.parametrize("runner", ["run_checked", "run_allowed_to_fail", "run_bounded_group"])
def test_network_reads_stop_before_spawning(
    git_checkout: Path, tick_budget: None, runner: str, caplog: pytest.LogCaptureFixture
) -> None:
    cmd = ["git", "-C", str(git_checkout)]
    if runner == "run_checked":
        run.run_checked([*cmd, "fetch", "origin"])
        run.run_checked([*cmd, "ls-remote", "origin"])
        with patch.object(run.subprocess, "Popen") as popen:
            with pytest.raises(run.GitNetworkBudgetExhausted, match="budget of 2 calls is spent"):
                run.run_checked([*cmd, "fetch", "origin"])
            popen.assert_not_called()
    else:
        call = run.run_allowed_to_fail if runner == "run_allowed_to_fail" else run.run_bounded_group
        assert call([*cmd, "fetch", "origin"], timeout=10, expected_codes=None).returncode == 0
        assert call([*cmd, "ls-remote", "origin"], timeout=10, expected_codes=None).returncode == 0
        with patch.object(run.subprocess, "Popen") as popen:
            for _ in range(2):
                result = call([*cmd, "fetch", "origin"], timeout=10, expected_codes=(0, 128))
                assert result.returncode == 128
                assert result.stdout == ""
                assert "budget of 2 calls is spent" in result.stderr
            popen.assert_not_called()
    assert sum("budget of 2 calls is spent" in record.message for record in caplog.records) == 1


def test_refusals_count_only_the_reads_the_budget_turned_away(git_checkout: Path, tick_budget: None) -> None:
    cmd = ["git", "-C", str(git_checkout)]
    run.run_checked([*cmd, "fetch", "origin"])
    run.run_checked([*cmd, "ls-remote", "origin"])
    run.run_checked([*cmd, "log", "-1"])
    assert run.git_network_refusals() == 0

    for expected in (1, 2):
        with pytest.raises(run.GitNetworkBudgetExhausted):
            run.run_checked([*cmd, "fetch", "origin"])
        assert run.git_network_refusals() == expected


def test_a_grant_allows_that_many_more_reads_only_inside_the_block(git_checkout: Path, tick_budget: None) -> None:
    cmd = ["git", "-C", str(git_checkout)]
    run.run_checked([*cmd, "fetch", "origin"])
    run.run_checked([*cmd, "ls-remote", "origin"])
    with pytest.raises(run.GitNetworkBudgetExhausted):
        run.run_checked([*cmd, "fetch", "origin"])

    with run.granted_git_network_reads(1):
        run.run_checked([*cmd, "ls-remote", "origin"])
        with pytest.raises(run.GitNetworkBudgetExhausted):
            run.run_checked([*cmd, "fetch", "origin"])

    with pytest.raises(run.GitNetworkBudgetExhausted):
        run.run_checked([*cmd, "ls-remote", "origin"])
    assert run.git_network_refusals() == 3


def test_every_grant_is_a_full_allowance_even_after_earlier_granted_reads_were_spent(
    git_checkout: Path, tick_budget: None
) -> None:
    cmd = ["git", "-C", str(git_checkout)]
    run.run_checked([*cmd, "fetch", "origin"])
    run.run_checked([*cmd, "ls-remote", "origin"])

    for _ in range(3):
        with run.granted_git_network_reads(2):
            run.run_checked([*cmd, "fetch", "origin"])
            run.run_checked([*cmd, "ls-remote", "origin"])
            with pytest.raises(run.GitNetworkBudgetExhausted):
                run.run_checked([*cmd, "fetch", "origin"])


def test_the_unspent_part_of_a_grant_is_withdrawn_even_when_the_block_raises(
    git_checkout: Path, tick_budget: None
) -> None:
    cmd = ["git", "-C", str(git_checkout)]

    def fail_inside_the_grant() -> None:
        with run.granted_git_network_reads(5):
            run.run_checked([*cmd, "fetch", "origin"])
            msg = "boom"
            raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="boom"):
        fail_inside_the_grant()

    run.run_checked([*cmd, "ls-remote", "origin"])
    with pytest.raises(run.GitNetworkBudgetExhausted):
        run.run_checked([*cmd, "fetch", "origin"])


def test_budget_is_shared_and_push_and_local_commands_are_free(git_checkout: Path, tick_budget: None) -> None:
    cmd = ["git", "-C", str(git_checkout)]
    for _ in range(3):
        run.run_checked([*cmd, "status", "--porcelain"])
        run.run_checked([*cmd, "rev-parse", "HEAD"])
        run.run_checked([*cmd, "push", "origin", "HEAD"])
    run.run_checked([*cmd, "fetch", "origin"])
    assert run.run_allowed_to_fail([*cmd, "ls-remote", "origin"]).returncode == 0
    with pytest.raises(run.GitNetworkBudgetExhausted):
        run.run_checked([*cmd, "fetch", "origin"])
    run.run_checked([*cmd, "push", "origin", "HEAD"])
    run.run_checked([*cmd, "log", "-1", "--oneline"])


def test_without_tick_marker_reads_are_unlimited(
    git_checkout: Path, tick_budget: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("T3_LOOPS_TICK_SUBPROCESS")
    for _ in range(10):
        assert run.run_checked(["git", "-C", str(git_checkout), "ls-remote", "origin"]).returncode == 0


@pytest.mark.parametrize("value", [None, "invalid", "-1", ""])
def test_missing_or_invalid_budget_uses_the_default(
    git_checkout: Path, tick_budget: None, monkeypatch: pytest.MonkeyPatch, value: str | None
) -> None:
    if value is None:
        monkeypatch.delenv(GIT_NETWORK_CALLS_SETTING)
    else:
        monkeypatch.setenv(GIT_NETWORK_CALLS_SETTING, value)
    cmd = ["git", "-C", str(git_checkout), "ls-remote", "origin"]
    for _ in range(DEFAULT_GIT_NETWORK_CALLS):
        run.run_checked(cmd)
    with pytest.raises(run.GitNetworkBudgetExhausted, match=f"budget of {DEFAULT_GIT_NETWORK_CALLS} calls is spent"):
        run.run_checked(cmd)


@pytest.mark.parametrize("verb", ["fetch", "ls-remote", "pull", "clone", "fetch-pack", "remote", "submodule"])
def test_all_network_read_verbs_are_refused_before_preflight(git_checkout: Path, tick_budget: None, verb: str) -> None:
    cmd = ["git", "-C", str(git_checkout)]
    for _ in range(2):
        run.run_checked([*cmd, "ls-remote", "origin"])
    args = ["--quiet", "update"] if verb in {"remote", "submodule"} else ["origin"]
    with patch.object(run.subprocess, "Popen") as popen:
        with pytest.raises(run.GitNetworkBudgetExhausted):
            run.run_checked([*cmd, verb, *args])
        popen.assert_not_called()


def test_background_and_streamed_reads_share_the_budget(git_checkout: Path, tick_budget: None) -> None:
    cmd = ["git", "-C", str(git_checkout), "ls-remote", "origin"]
    with run.spawn(cmd, stdout=run.PIPE, stderr=run.PIPE) as process:
        process.communicate(timeout=10)
        assert process.returncode == 0
    assert run.run_streamed(cmd) == 0
    with patch.object(run.subprocess, "Popen") as popen:
        with pytest.raises(run.GitNetworkBudgetExhausted):
            run.spawn(cmd)
        assert run.run_streamed(cmd, check=False) == 128
        popen.assert_not_called()


def test_concurrent_reads_cannot_exceed_budget(git_checkout: Path, tick_budget: None) -> None:
    cmd = ["git", "-C", str(git_checkout), "ls-remote", "origin"]
    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(lambda _: run.run_allowed_to_fail(cmd, expected_codes=None), range(8)))
    assert sorted(result.returncode for result in results) == [0, 0, 128, 128, 128, 128, 128, 128]


@pytest.mark.parametrize("runner", ["run_allowed_to_fail", "run_bounded_group"])
def test_an_untrusted_hooks_path_refusal_is_not_read_as_an_allowed_exit_code(git_checkout: Path, runner: str) -> None:
    run.run_checked(["git", "-C", str(git_checkout), "config", "core.hooksPath", str(git_checkout / "planted-hooks")])
    merge = ["git", "-C", str(git_checkout), "merge", "--ff-only", "HEAD"]

    with pytest.raises(run.CommandFailedError, match="untrusted"):
        getattr(run, runner)(merge, expected_codes=(0, 1), timeout=10)

    assert getattr(run, runner)(merge, expected_codes=None, timeout=10).returncode == 1


class TestTickMutex(TestCase):
    def test_second_tick_does_not_run_jobs_while_first_holds_mutex(self) -> None:
        assert LoopLease.objects.acquire("loop-tick:inbox", owner="first-tick")
        try:
            with (
                patch.dict(os.environ, {KUBERNETES_HOST_VARIABLE: "10.0.0.1"}),
                patch.object(LoopLease.objects, "claim_ownership", return_value=(True, "tick-owner")),
                patch("teatree.loops.connector_preflight.run_loop_connector_preflight"),
                patch("teatree.core.backend_factory.iter_overlay_backends", return_value=[]),
                patch("teatree.loop.tick.run_tick") as jobs,
            ):
                output = io.StringIO()
                call_command("loops_tick", loop="inbox", stdout=output, stderr=output)
            assert "another tick is already running for this loop" in output.getvalue()
            jobs.assert_not_called()
            assert LoopLease.objects.get(name="loop-tick:inbox").owner == "first-tick"
        finally:
            LoopLease.objects.release("loop-tick:inbox", owner="first-tick")


class TestPullMainCloneBudget(TestCase):
    @pytest.fixture(autouse=True)
    def _clone(self, tmp_path: Path) -> None:
        self.clone = tmp_path / "clone"
        self.clone.mkdir()

    def scan(self, reason: str) -> None:
        scanner = pull_main_clone.PullMainCloneScanner(repos=(("t3-teatree:clone", self.clone),))
        with patch.object(
            pull_main_clone, "_attempt_pull", return_value=pull_main_clone._PullOutcome("failed", reason)
        ):
            scanner.scan()

    def test_a_clone_the_budget_refused_gets_no_cooldown_marker(self) -> None:
        self.scan(f"fetch:{spent_message(8)}")

        assert not PullMainCloneMarker.objects.exists()

    def test_any_other_failure_still_records_its_marker(self) -> None:
        self.scan("fetch:could not resolve host")

        assert PullMainCloneMarker.objects.filter(repo_label="t3-teatree:clone").exists()

    def test_clones_pulled_longest_ago_go_first_so_a_refused_clone_cannot_starve(self) -> None:
        recent = self.clone.parent / "recent"
        recent.mkdir()
        PullMainCloneMarker.objects.create(
            repo_label="t3-teatree:recent",
            repo_path=str(recent),
            last_pull_at=timezone.now(),
            last_outcome="up_to_date",
        )
        scanner = pull_main_clone.PullMainCloneScanner(
            repos=(("t3-teatree:recent", recent), ("t3-teatree:clone", self.clone))
        )

        assert [label for label, _ in scanner._least_recently_pulled_first()] == [
            "t3-teatree:clone",
            "t3-teatree:recent",
        ]


def test_a_remote_read_the_budget_refused_is_deferred_not_unknown(git_checkout: Path, tick_budget: None) -> None:
    for _ in range(2):
        run.run_checked(["git", "-C", str(git_checkout), "ls-remote", "origin"])

    assert queued_task_freshness._remote_branch_state(str(git_checkout), "main") == "deferred"
