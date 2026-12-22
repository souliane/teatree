import argparse
import asyncio
import json
import sys
from dataclasses import dataclass
from pathlib import Path

from teatree.agents.live_control import LiveTask
from teatree.agents.live_mailbox import LiveMailboxBroker
from teatree.agents.live_registry import shared_registry


@dataclass
class ScriptedCapture:
    tool_calls: int = 0
    context_tokens: int | None = None
    compactions: int = 0
    last_event_at: float | None = None
    result_message: object = None
    open_tool: tuple[str, float] | None = None


class ScriptedSteerSession:
    def __init__(self, *, event_log: Path | None = None, never_accept: bool = False) -> None:
        self.accepted: list[str] = []
        self._event_log = event_log
        self._never_accept = never_accept

    async def steer(self, text: str, *, input_id: str, wait: float) -> None:
        del input_id, wait
        self._record("entered", text)
        if self._never_accept:
            await asyncio.Event().wait()
        self.accepted.append(text)
        self._record("accepted", text)

    async def interrupt(self) -> None:
        return None

    def _record(self, event: str, text: str) -> None:
        if self._event_log is not None:
            with self._event_log.open("a", encoding="utf-8") as log:
                log.write(json.dumps([event, text]) + "\n")


def scripted_task(pk: int) -> LiveTask:
    return LiveTask(pk=pk, ticket=None, phase="coding", harness="scripted", model="scripted")


async def serve(live_dir: Path, task_pk: int, event_log: Path, *, never_accept: bool) -> None:
    session = ScriptedSteerSession(event_log=event_log, never_accept=never_accept)
    with LiveMailboxBroker(runtime_dir=live_dir):
        async with shared_registry().attach(scripted_task(task_pk), ScriptedCapture()) as live:
            live.bind(session)
            await asyncio.to_thread(sys.stdin.read)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("live_dir", type=Path)
    parser.add_argument("task", type=int)
    parser.add_argument("event_log", type=Path)
    parser.add_argument("--never-accept", action="store_true")
    args = parser.parse_args()
    asyncio.run(serve(args.live_dir, args.task, args.event_log, never_accept=args.never_accept))


if __name__ == "__main__":
    main()
