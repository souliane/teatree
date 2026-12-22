import asyncio
from pathlib import Path

from teatree.agents.live_framing import MAX_INPUT_BYTES, frame_operator_input
from teatree.agents.live_mailbox import LiveMailboxBroker
from teatree.agents.live_registry import shared_registry
from tests.teatree_live_control.live_scripted_worker import ScriptedCapture, ScriptedSteerSession, scripted_task
from tests.teatree_live_control.live_worker_kit import LiveCliRun, run_live

TASK = 4601
REJECTED_EXIT = 3


async def _steer_at_and_over_the_limit(
    session: ScriptedSteerSession, at_limit: str, over_limit: str
) -> list[LiveCliRun]:
    async with shared_registry().attach(scripted_task(TASK), ScriptedCapture()) as live:
        live.bind(session)
        return [
            await asyncio.to_thread(run_live, "steer", str(TASK), "--text", text, "--command-id", command_id)
            for text, command_id in ((at_limit, "fits-exactly"), (over_limit, "one-byte-over"))
        ]


def test_an_oversize_steer_is_refused_too_large_before_it_reaches_the_session(live_dir: Path) -> None:
    session = ScriptedSteerSession()
    at_limit, over_limit = "a" * MAX_INPUT_BYTES, "a" * (MAX_INPUT_BYTES + 1)

    with LiveMailboxBroker(runtime_dir=live_dir):
        accepted, refused = asyncio.run(_steer_at_and_over_the_limit(session, at_limit, over_limit))

    assert (accepted.exit_code, accepted.receipt["outcome"], accepted.receipt["code"]) == (
        0,
        "accepted_current_turn",
        None,
    )
    assert (refused.exit_code, refused.receipt["outcome"], refused.receipt["code"]) == (
        REJECTED_EXIT,
        "rejected",
        "too_large",
    )
    assert session.accepted == [frame_operator_input(at_limit, "fits-exactly")]
