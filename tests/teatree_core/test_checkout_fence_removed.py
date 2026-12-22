"""A writing task is dispatched on any checkout; only the occupancy claim refuses a second writer."""

import contextlib
import io
import os
import subprocess
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from django.core.management import call_command
from django.utils import timezone

from teatree.agents import runner
from teatree.core.cleanup.cleanup_busy_guards import checkout_removal_lock
from teatree.core.cleanup.process_table import ProcessTable
from teatree.core.cleanup.unshipped_restore import restore_bundle
from teatree.core.cleanup.unshipped_work import capture_unshipped_work
from teatree.core.models import Session, Task, TaskAttempt, Ticket, UnshippedWorkRecord, Worktree
from teatree.core.models.checkout_exit import mark_verified_checkout_run
from teatree.core.models.usage_window_state import CHECKOUT_PARKED_PREFIX
from teatree.core.worktree.checkout_fence import claim_task_checkout_or_park, park_task_checkout
from teatree.core.worktree.occupancy import (
    WorktreeOccupancyLostError,
    WorktreeOccupiedError,
    acquire,
    occupy_ticket_checkout,
    recording_task_checkout,
    release,
    renew_ticket_checkout,
    task_holder_id,
)
from teatree.loop.scanners.stuck_checkout_recheck import StuckCheckoutRecheckScanner

pytestmark = pytest.mark.django_db

HOST_TABLE = ProcessTable(paths=frozenset(), source="host-proc")
CLEAN_GIT_ENV = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}


def _git(path: Path, *args: str) -> None:
    identity = ["-c", "user.name=t", "-c", "user.email=t@t", "-c", "commit.gpgsign=false"]
    subprocess.run(["git", "-C", str(path), *identity, *args], check=True, capture_output=True, env=CLEAN_GIT_ENV)


FACTORY = "example-group/tooling/example-factory"
BILLINGAPI = "example-group/tooling/billingapi"
FORGE_CONFIG = "forge.gitconfig"


def _clone_of_a_pushed_branch(tmp_path: Path, name: str = "checkout", project: str = FACTORY) -> Path:
    origin = tmp_path / f"{name}-origin.git"
    origin.mkdir()
    _git(origin, "init", "--bare", "--initial-branch=main")
    checkout = tmp_path / name
    subprocess.run(
        ["git", "clone", "--quiet", str(origin), str(checkout)], check=True, capture_output=True, env=CLEAN_GIT_ENV
    )
    (checkout / "README.md").write_text("seed\n")
    _git(checkout, "add", "README.md")
    _git(checkout, "commit", "-m", "seed")
    _git(checkout, "push", "--quiet", "origin", "main")
    _git(checkout, "checkout", "-b", "feature")
    _git(checkout, "push", "--quiet", "-u", "origin", "feature")
    address = f"git@{name}.example.test:{project}.git"
    _git(checkout, "remote", "set-url", "origin", address)
    with (tmp_path / FORGE_CONFIG).open("a", encoding="utf-8") as served:
        served.write(f'[url "{origin}"]\n\tinsteadOf = {address}\n')
    return checkout


@pytest.fixture(autouse=True)
def salvage_under_tmp_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("teatree.core.cleanup.unshipped_work.get_data_dir", lambda namespace: tmp_path / "salvage")


@pytest.fixture(autouse=True)
def checkouts_name_their_forge_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / FORGE_CONFIG))


@pytest.fixture
def checkout(tmp_path: Path) -> Path:
    return _clone_of_a_pushed_branch(tmp_path)


@pytest.fixture
def ticket(checkout: Path) -> Ticket:
    ticket = Ticket.objects.create(
        overlay="t3-teatree",
        issue_url="https://gitlab.com/example/repo/-/work_items/17",
        repos=["example-factory"],
    )
    Worktree.objects.create(
        ticket=ticket,
        overlay="t3-teatree",
        repo_path="example-factory",
        branch="feature",
        extra={"worktree_path": str(checkout)},
    )
    return ticket


def _worktree(ticket: Ticket) -> Worktree:
    return Worktree.objects.get(ticket=ticket, repo_path="example-factory")


def _task(ticket: Ticket, phase: str = "coding") -> Task:
    return Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket), phase=phase)


def _claimed(task: Task) -> Task:
    Task.objects.filter(pk=task.pk).update(
        status=Task.Status.CLAIMED, claimed_by="worker-A", claimed_by_session="session-A"
    )
    return Task.objects.get(pk=task.pk)


def _claim_dispatch(task: Task) -> bool:
    return claim_task_checkout_or_park(task) is None


def _run_agent_dispatch(task: Task) -> bool:
    reached: list[bool] = []

    def harness(*_: object, **__: object) -> TaskAttempt:
        reached.append(True)
        message = "the harness ended the run"
        raise RuntimeError(message)

    with (
        patch.object(runner, "_run_agent", side_effect=harness),
        patch.object(runner, "settle_cancelled_checkout"),
        patch("teatree.core.worktree.occupancy.finish_owned_checkout_processes", return_value=()),
        contextlib.suppress(RuntimeError),
    ):
        runner.run_agent(_claimed(task), phase="coding", overlay_skill_metadata=MagicMock())
    return bool(reached)


DISPATCHES = pytest.mark.parametrize("dispatch", [_claim_dispatch, _run_agent_dispatch], ids=["loop", "worker"])


def _checkout_parks(task: Task) -> int:
    return TaskAttempt.objects.filter(task=task, error__startswith=CHECKOUT_PARKED_PREFIX).count()


def _held_sibling(ticket: Ticket, tmp_path: Path) -> Worktree:
    sibling = Worktree.objects.create(
        ticket=ticket,
        overlay="t3-teatree",
        repo_path="billingapi",
        branch="feature",
        extra={"worktree_path": str(_clone_of_a_pushed_branch(tmp_path, "sibling", BILLINGAPI))},
    )
    acquire(sibling, holder="someone-else", holder_session="their-session")
    return sibling


def _free_sibling(ticket: Ticket, path: Path) -> Worktree:
    return Worktree.objects.create(
        ticket=ticket,
        overlay="t3-teatree",
        repo_path="billingapi",
        branch="feature",
        extra={"worktree_path": str(path)},
    )


def _original_bundles(prefix: str) -> list[Path]:
    name = Path(prefix).name
    history = Path(prefix).parent / "history"
    return [
        entry / name
        for entry in history.iterdir()
        if "original" in (entry / f"{name}.uncommitted.patch").read_text(encoding="utf-8")
    ]


def _survivor_only_under(held: Path) -> Callable[..., tuple[str, ...]]:
    return lambda path, **_: ("survivor",) if path == held else ()


class TestCheckoutFenceRemoved:
    @DISPATCHES
    def test_a_checkout_with_uncommitted_files_is_dispatched_and_its_work_is_captured(
        self, ticket: Ticket, checkout: Path, dispatch: Callable[[Task], bool]
    ) -> None:
        (checkout / "dirty.txt").write_text("work nobody committed\n")
        task = _task(ticket)

        assert dispatch(task)

        assert _checkout_parks(task) == 0
        record = UnshippedWorkRecord.objects.get(checkout_path=str(checkout))
        assert record.dirty_paths == ["dirty.txt"]

    @DISPATCHES
    def test_a_branch_ahead_of_origin_with_no_owned_pull_request_is_dispatched(
        self, ticket: Ticket, checkout: Path, dispatch: Callable[[Task], bool]
    ) -> None:
        (checkout / "work.txt").write_text("unpushed\n")
        _git(checkout, "add", "work.txt")
        _git(checkout, "commit", "-m", "work")
        task = _task(ticket)

        assert dispatch(task)

        assert _checkout_parks(task) == 0
        assert UnshippedWorkRecord.objects.get(checkout_path=str(checkout)).unpushed_commits

    def test_a_failed_capture_does_not_stop_the_dispatch(self, ticket: Ticket, checkout: Path) -> None:
        (checkout / "dirty.txt").write_text("work nobody committed\n")
        task = _task(ticket)

        with patch(
            "teatree.core.worktree.checkout_fence.capture_unshipped_work", side_effect=RuntimeError("disk full")
        ) as capture:
            assert _claim_dispatch(task)

        capture.assert_called_once()
        assert _checkout_parks(task) == 0

    def test_attest_exits_one_names_the_removal_and_records_nothing(self, ticket: Ticket, checkout: Path) -> None:
        stderr = io.StringIO()

        with pytest.raises(SystemExit) as refused:
            call_command("worktree", "attest", str(checkout), stderr=stderr)

        assert refused.value.code == 1
        assert "removed" in stderr.getvalue()
        assert "attested_state" not in _worktree(ticket).get_extra()

    def test_a_second_writer_is_refused_naming_the_holder_and_admitted_after_the_release(self, ticket: Ticket) -> None:
        first, second = _claimed(_task(ticket)), _task(ticket, phase="testing")
        assert _claim_dispatch(first)

        refused = claim_task_checkout_or_park(second)

        assert isinstance(refused, TaskAttempt)
        assert task_holder_id(first) in refused.error
        release(_worktree(ticket), holder=task_holder_id(first), holder_session=first.claimed_by_session)
        assert _claim_dispatch(second)

    @DISPATCHES
    def test_a_sibling_checkout_held_by_another_writer_refuses_the_dispatch_and_wakes_it_on_the_release(
        self, ticket: Ticket, tmp_path: Path, dispatch: Callable[[Task], bool]
    ) -> None:
        sibling = _held_sibling(ticket, tmp_path)
        task = _task(ticket)

        assert not dispatch(task)

        refusal = TaskAttempt.objects.filter(task=task, error__startswith=CHECKOUT_PARKED_PREFIX).get()
        assert "someone-else" in refusal.error
        assert refusal.result["occupied_by"] == {"holder": "someone-else", "session": "their-session"}
        assert _worktree(ticket).occupied_by == ""
        assert Task.objects.get(pk=task.pk).not_before > timezone.now()

        release(sibling, holder="someone-else", holder_session="their-session")

        woken = Task.objects.get(pk=task.pk)
        assert woken.status == Task.Status.PENDING
        assert woken.not_before <= timezone.now()
        assert dispatch(woken)

    @DISPATCHES
    def test_a_run_holds_a_free_sibling_checkout_so_another_ticket_cannot_start_on_it_until_the_release(
        self, ticket: Ticket, tmp_path: Path, dispatch: Callable[[Task], bool]
    ) -> None:
        shared = _clone_of_a_pushed_branch(tmp_path, "shared", BILLINGAPI)
        sibling = _free_sibling(ticket, shared)
        runner_task = _claimed(_task(ticket))
        assert _claim_dispatch(runner_task)
        assert Worktree.objects.get(pk=sibling.pk).occupied_by == task_holder_id(runner_task)
        other = Ticket.objects.create(
            overlay="t3-teatree", issue_url="https://gitlab.com/example/repo/-/work_items/19", repos=["billingapi"]
        )
        other_row = _free_sibling(other, shared)
        waiting = _task(other)

        assert not dispatch(waiting)

        refusal = TaskAttempt.objects.filter(task=waiting, error__startswith=CHECKOUT_PARKED_PREFIX).get()
        assert task_holder_id(runner_task) in refusal.error
        assert Worktree.objects.get(pk=other_row.pk).occupied_by == ""
        release(_worktree(ticket), holder=task_holder_id(runner_task), holder_session=runner_task.claimed_by_session)
        assert Worktree.objects.get(pk=sibling.pk).occupied_by == ""
        assert dispatch(Task.objects.get(pk=waiting.pk))

    def test_renewing_the_claim_renews_every_checkout_the_run_holds_and_a_lost_one_aborts_it(
        self, ticket: Ticket, tmp_path: Path
    ) -> None:
        sibling = _free_sibling(ticket, _clone_of_a_pushed_branch(tmp_path, "sibling", BILLINGAPI))
        runner_task = _claimed(_task(ticket))
        assert _claim_dispatch(runner_task)
        soon = timezone.now() + timedelta(minutes=1)
        Worktree.objects.filter(pk=sibling.pk).update(occupancy_expires_at=soon)
        identity = {"holder": task_holder_id(runner_task), "holder_session": runner_task.claimed_by_session}

        renew_ticket_checkout(ticket, **identity)

        assert Worktree.objects.get(pk=sibling.pk).occupancy_expires_at > timezone.now() + timedelta(minutes=10)
        Worktree.objects.filter(pk=sibling.pk).update(occupied_by="someone-else", occupied_by_session="their-session")
        with pytest.raises(WorktreeOccupancyLostError, match="someone-else"):
            renew_ticket_checkout(ticket, **identity)

    def test_repeated_sibling_refusals_do_not_halt_the_ticket(self, ticket: Ticket, tmp_path: Path) -> None:
        _held_sibling(ticket, tmp_path)
        task = _task(ticket)

        for _ in range(4):
            assert not _claim_dispatch(task)

        ticket.refresh_from_db()
        assert "stuck_halt" not in (ticket.extra or {})

    @pytest.mark.parametrize("cleanup_captures_in_between", [False, True], ids=["dispatch-only", "cleanup-in-between"])
    def test_the_original_uncommitted_bytes_stay_restorable_after_a_failed_run_edits_them(
        self, ticket: Ticket, checkout: Path, tmp_path: Path, *, cleanup_captures_in_between: bool
    ) -> None:
        (checkout / "dirty.txt").write_text("original\n")
        first = _task(ticket)
        assert _claim_dispatch(first)
        prefix = UnshippedWorkRecord.objects.get(checkout_path=str(checkout)).artifact_prefix
        release(_worktree(ticket), holder=task_holder_id(first), holder_session=first.claimed_by_session)
        (checkout / "dirty.txt").write_text("edited by the failed run\n")
        if cleanup_captures_in_between:
            capture_unshipped_work(checkout, branch="feature", overlay="t3-teatree")

        assert _claim_dispatch(_task(ticket, phase="testing"))

        kept = _original_bundles(prefix)
        assert len(kept) == 1
        elsewhere = _clone_of_a_pushed_branch(tmp_path, "elsewhere")
        assert restore_bundle(str(kept[0]), elsewhere).ok
        assert (elsewhere / "dirty.txt").read_text() == "original\n"
        latest = _clone_of_a_pushed_branch(tmp_path, "latest")
        assert restore_bundle(str(checkout), latest).ok
        assert (latest / "dirty.txt").read_text() == "edited by the failed run\n"

    @DISPATCHES
    def test_two_tickets_with_rows_on_one_checkout_exclude_each_other(
        self, ticket: Ticket, checkout: Path, dispatch: Callable[[Task], bool]
    ) -> None:
        other = Ticket.objects.create(
            overlay="t3-teatree", issue_url="https://gitlab.com/example/repo/-/work_items/18", repos=["example-factory"]
        )
        Worktree.objects.create(
            ticket=other,
            overlay="t3-teatree",
            repo_path="example-factory",
            branch="feature",
            extra={"worktree_path": str(checkout)},
        )
        holder = _claimed(_task(ticket))
        assert _claim_dispatch(holder)
        waiting = _task(other)

        assert not dispatch(waiting)

        refusal = TaskAttempt.objects.filter(task=waiting, error__startswith=CHECKOUT_PARKED_PREFIX).get()
        assert task_holder_id(holder) in refusal.error
        assert _worktree(other).occupied_by == ""
        release(_worktree(ticket), holder=task_holder_id(holder), holder_session=holder.claimed_by_session)
        assert dispatch(Task.objects.get(pk=waiting.pk))

    def test_a_surviving_process_keeps_the_claim_and_records_no_deferred_exit(self, ticket: Ticket) -> None:
        task = _claimed(_task(ticket))
        assert _claim_dispatch(task)

        with (
            patch("teatree.core.worktree.occupancy.finish_owned_checkout_processes", return_value=("survivor",)),
            patch("teatree.core.worktree.occupancy.page_surviving_checkout"),
            recording_task_checkout(task),
        ):
            mark_verified_checkout_run()

        worktree = _worktree(ticket)
        assert worktree.occupied_by == task_holder_id(task)
        assert "deferred_exit" not in worktree.get_extra()

    def test_a_retained_claim_stays_while_a_child_still_holds_the_checkout_after_its_owner_is_gone(
        self, ticket: Ticket, checkout: Path
    ) -> None:
        first = _claimed(_task(ticket))
        assert _claim_dispatch(first)
        with (
            patch("teatree.core.worktree.occupancy.finish_owned_checkout_processes", return_value=("survivor",)),
            patch("teatree.core.worktree.occupancy.page_surviving_checkout"),
            recording_task_checkout(first),
        ):
            mark_verified_checkout_run()
        assert "attested_state" not in _worktree(ticket).get_extra()
        Task.objects.filter(pk=first.pk).update(status=Task.Status.FAILED)
        second = _task(ticket, phase="testing")
        admit = occupy_ticket_checkout(ticket, holder=task_holder_id(second), holder_session="session-B")

        with (
            patch(
                "teatree.core.worktree.occupancy.read_process_table",
                return_value=ProcessTable(paths=frozenset({checkout}), source="host-proc"),
            ),
            pytest.raises(WorktreeOccupiedError, match=task_holder_id(first)),
            admit,
        ):
            pass

        assert _worktree(ticket).occupied_by == task_holder_id(first)
        with (
            patch("teatree.core.worktree.occupancy.read_process_table", return_value=HOST_TABLE),
            occupy_ticket_checkout(ticket, holder=task_holder_id(second), holder_session="session-B"),
        ):
            assert _worktree(ticket).occupied_by == task_holder_id(second)

    def test_a_child_still_writing_in_a_sibling_keeps_the_whole_claim_when_the_run_completes(
        self, ticket: Ticket, tmp_path: Path
    ) -> None:
        sibling_path = _clone_of_a_pushed_branch(tmp_path, "sibling", BILLINGAPI)
        sibling = _free_sibling(ticket, sibling_path)
        task = _claimed(_task(ticket))
        assert _claim_dispatch(task)

        with (
            patch(
                "teatree.core.worktree.occupancy.finish_owned_checkout_processes",
                side_effect=_survivor_only_under(sibling_path),
            ),
            patch("teatree.core.worktree.occupancy.page_surviving_checkout"),
            recording_task_checkout(task),
        ):
            mark_verified_checkout_run()

        assert _worktree(ticket).occupied_by == task_holder_id(task)
        assert Worktree.objects.get(pk=sibling.pk).occupied_by == task_holder_id(task)

    def test_a_retained_claim_stays_while_a_child_holds_only_a_sibling_after_its_owner_is_gone(
        self, ticket: Ticket, tmp_path: Path
    ) -> None:
        sibling_path = _clone_of_a_pushed_branch(tmp_path, "sibling", BILLINGAPI)
        sibling = _free_sibling(ticket, sibling_path)
        first = _claimed(_task(ticket))
        assert _claim_dispatch(first)
        Task.objects.filter(pk=first.pk).update(status=Task.Status.FAILED)
        second = _task(ticket, phase="testing")
        child_in_sibling = ProcessTable(paths=frozenset({sibling_path}), source="host-proc")

        with (
            patch("teatree.core.worktree.occupancy.read_process_table", return_value=child_in_sibling),
            pytest.raises(WorktreeOccupiedError, match=task_holder_id(first)),
            occupy_ticket_checkout(ticket, holder=task_holder_id(second), holder_session="session-B"),
        ):
            pass

        assert _worktree(ticket).occupied_by == task_holder_id(first)
        assert Worktree.objects.get(pk=sibling.pk).occupied_by == task_holder_id(first)
        with (
            patch("teatree.core.worktree.occupancy.read_process_table", return_value=HOST_TABLE),
            occupy_ticket_checkout(ticket, holder=task_holder_id(second), holder_session="session-B"),
        ):
            assert Worktree.objects.get(pk=sibling.pk).occupied_by == task_holder_id(second)

    def test_a_cleanup_holding_a_sibling_checkout_lock_refuses_the_whole_claim_until_it_lets_go(
        self, ticket: Ticket, tmp_path: Path
    ) -> None:
        sibling_path = _clone_of_a_pushed_branch(tmp_path, "sibling", BILLINGAPI)
        sibling = _free_sibling(ticket, sibling_path)
        task = _claimed(_task(ticket))

        with checkout_removal_lock(sibling_path, sibling):
            refused = claim_task_checkout_or_park(task)

        assert isinstance(refused, TaskAttempt)
        assert "busy or unavailable" in refused.error
        assert _worktree(ticket).occupied_by == ""
        assert Worktree.objects.get(pk=sibling.pk).occupied_by == ""
        assert _claim_dispatch(Task.objects.get(pk=task.pk))
        assert Worktree.objects.get(pk=sibling.pk).occupied_by == task_holder_id(task)

    def test_a_finished_run_releases_the_checkout_and_records_no_attestation(self, ticket: Ticket) -> None:
        task = _claimed(_task(ticket))
        assert _claim_dispatch(task)

        with (
            patch("teatree.core.worktree.occupancy.finish_owned_checkout_processes", return_value=()),
            patch("teatree.core.worktree.occupancy.read_process_table", return_value=HOST_TABLE),
            recording_task_checkout(task),
        ):
            mark_verified_checkout_run()

        worktree = _worktree(ticket)
        assert worktree.occupied_by == ""
        assert "attested_state" not in worktree.get_extra()

    def test_one_scanner_pass_releases_a_checkout_parked_task_and_its_halt(
        self, ticket: Ticket, checkout: Path
    ) -> None:
        (checkout / "dirty.txt").write_text("work nobody committed\n")
        task = _task(ticket)
        for _ in range(3):
            park_task_checkout(task, reason="checkout holds 1 uncommitted file(s)")
        ticket.refresh_from_db()
        assert str(ticket.extra["stuck_halt"]["reason"]).startswith("checkout parked: ")
        assert Task.objects.get(pk=task.pk).not_before > timezone.now()

        signals = StuckCheckoutRecheckScanner.scan()

        ticket.refresh_from_db()
        assert [signal.kind for signal in signals] == ["checkout_park.rearmed"]
        assert "stuck_halt" not in ticket.extra
        assert Task.objects.get(pk=task.pk).not_before <= timezone.now()
