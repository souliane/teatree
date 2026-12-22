from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from teatree.agents.live_client import LiveClient, LiveDeliveryUnknownError, WorkerSessionFacts
from teatree.agents.live_framing import frame_operator_input
from tests.teatree_live_control.live_worker_kit import (
    WAIT_SECONDS,
    LiveCliRun,
    Worker,
    await_session,
    run_live,
    running_worker,
    wait_until,
)

TASK = 4501
STEER_TEXT = "switch to the narrow repro"
STEER_COMMAND = "steer-from-client"
CLI_TEXT = "also run the formatter"
CLI_COMMAND = "steer-from-cli"
STEER_FRAMED = frame_operator_input(STEER_TEXT, STEER_COMMAND)
IN_FLIGHT_FRAMED = (STEER_FRAMED, frame_operator_input(CLI_TEXT, CLI_COMMAND))
BOTH_ENTERED = sorted(("entered", framed) for framed in IN_FLIGHT_FRAMED)
REJECTED_EXIT = 3
UNKNOWN_DELIVERY_EXIT = 4
OFFLINE_EXIT = 5


def _kill_with_two_steers_in_flight(client: LiveClient, worker: Worker) -> tuple[LiveCliRun, BaseException | None]:
    with ThreadPoolExecutor(max_workers=2) as pool:
        by_client = pool.submit(client.steer, TASK, STEER_TEXT, command_id=STEER_COMMAND)
        by_cli = pool.submit(run_live, "steer", str(TASK), "--text", CLI_TEXT, "--command-id", CLI_COMMAND)
        wait_until(lambda: sorted(worker.events()) == BOTH_ENTERED, "both steers to have entered the session")
        worker.kill()
        cli_run = by_cli.result(timeout=WAIT_SECONDS)
        client_error = by_client.exception(timeout=WAIT_SECONDS)
    return cli_run, client_error


def _retry_with_the_fence_of(before_restart: WorkerSessionFacts) -> LiveCliRun:
    return run_live(
        "steer",
        str(TASK),
        "--text",
        STEER_TEXT,
        "--command-id",
        STEER_COMMAND,
        "--attempt",
        before_restart["attempt"],
        "--generation",
        before_restart["generation"],
    )


def test_a_worker_killed_with_a_steer_in_flight_leaves_unknown_delivery_and_nothing_replays(
    control_dir: Path, live_dir: Path, task_list_without_database: None
) -> None:
    client = LiveClient(live_dir=live_dir)

    with running_worker(
        live_dir, control_dir / "first.jsonl", task=TASK, generation="gen-1", never_accept=True
    ) as first:
        before_restart = await_session(client, TASK, first)
        cli_run, client_error = _kill_with_two_steers_in_flight(client, first)

    assert isinstance(client_error, LiveDeliveryUnknownError)
    assert cli_run.exit_code == UNKNOWN_DELIVERY_EXIT
    assert (cli_run.receipt["command_id"], cli_run.receipt["outcome"]) == (CLI_COMMAND, "unknown_delivery")
    assert "never resend blindly" in cli_run.stderr
    assert sorted(first.events()) == BOTH_ENTERED

    with running_worker(live_dir, control_dir / "second.jsonl", task=TASK, generation="gen-2") as second:
        after_restart = await_session(client, TASK, second)
        stale = _retry_with_the_fence_of(before_restart)
        replayed = second.events()
        deliberate = client.steer(TASK, STEER_TEXT, command_id=STEER_COMMAND)
        second.kill()
        offline = run_live("steer", str(TASK), "--text", STEER_TEXT, "--command-id", "with-no-worker")

    assert (before_restart["generation"], after_restart["generation"]) == ("gen-1", "gen-2")
    assert before_restart["attempt"] != after_restart["attempt"]
    assert (stale.exit_code, stale.receipt["outcome"], stale.receipt["code"]) == (
        REJECTED_EXIT,
        "rejected",
        "stale_command",
    )
    assert replayed == []
    assert deliberate["outcome"] == "accepted_current_turn"
    assert second.events() == [("entered", STEER_FRAMED), ("accepted", STEER_FRAMED)]
    assert offline.exit_code == OFFLINE_EXIT
    assert "offline: no live worker answered" in offline.stderr
