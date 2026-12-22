"""``t3 <overlay> live`` — find, inspect (passive) and steer (active) sessions running now on this host's workers.

A partial list still returns sessions from answering workers. Both output formats name unreadable workers on stderr.
"""

import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from typing import IO, Annotated, NoReturn, cast

import click
import typer
from django.db import DatabaseError
from django_typer.management import DTCommand, TyperCommand, command

from teatree.agents.coordinator_recent_work import listed_ticket_title
from teatree.agents.live_client import (
    FenceOverride,
    LiveClient,
    LiveDeliveryUnknownError,
    LiveOfflineError,
    LiveRefusedError,
    WorkerSessionFacts,
)
from teatree.agents.live_control import DEFAULT_STEER_WAIT_SECONDS, pause_text, shell_operator
from teatree.agents.live_receipt import ReceiptPayload
from teatree.core.machine_output import emit
from teatree.core.models import Task
from teatree.core.table_output import print_table
from teatree.utils.stdin_text import text_or_stdin
from teatree.utils.thread_db import close_thread_db_connections

EXIT_REJECTED = 3
EXIT_UNKNOWN_DELIVERY = 4
EXIT_OFFLINE = 5
PASSIVE_LABEL = "PASSIVE — read-only; the agent is not contacted"
ACTIVE_LABEL = "ACTIVE — enters the agent's context"
_EXIT_BY_OUTCOME = {
    "accepted_current_turn": 0,
    "accepted_new_turn": 0,
    "accepted_next_turn": 0,
    "paused": 0,
    "resumed": 0,
    "rejected": EXIT_REJECTED,
    "unknown_delivery": EXIT_UNKNOWN_DELIVERY,
}

_JsonOption = Annotated[bool, typer.Option("--json", help="Emit JSON on stdout instead of the human view.")]
_TaskArgument = Annotated[int, typer.Argument(help="The task id, as `live list` shows it.")]


def _task_list_status(task: int) -> str:
    try:
        status = Task.objects.filter(pk=task).values_list("status", flat=True).first()
    except DatabaseError as exc:
        return f"unreadable: {type(exc).__name__}"
    return status or "no such task"


def _named(task: int) -> dict[str, str]:
    try:
        row = Task.objects.select_related("ticket").filter(pk=task).first()
    except DatabaseError:
        return {"title": f"task {task}", "link": ""}
    finally:
        close_thread_db_connections()
    if row is None:
        return {"title": "(no such task)", "link": ""}
    return {"title": listed_ticket_title(row.ticket), "link": row.ticket.issue_url}


def _offline_message(task: int, reason: str) -> str:
    return (
        f"offline: {reason} (task {task} in the task list: {_task_list_status(task)}). Live control reaches only "
        "running sessions; hand work over durably instead — answer a parked owner question in its "
        "Slack thread, or queue work through `t3 <overlay> tasks create`.\n"
    )


def _render_rows(rows: list[WorkerSessionFacts], stream: IO[str]) -> None:
    print_table(
        ["Task", "Ticket", "Phase", "Harness", "State", "Steerable", "Elapsed s", "Tools", "Open tool", "Worker"],
        [
            [
                row["task"],
                row["ticket"],
                row["phase"],
                row["harness"],
                row["state"],
                "yes" if row["steerable"] else "no",
                row["elapsed_seconds"],
                row["tool_calls"],
                row["open_tool"] or "",
                row["worker"],
            ]
            for row in rows
        ],
        title="Live sessions",
        stream=stream,
    )


def _render_fields(facts: Mapping[str, object], stream: IO[str]) -> None:
    for key, value in facts.items():
        stream.write(f"{key}: {value}\n")


def _capture_attempt(ctx: click.Context, _param: click.Parameter, value: str | None) -> None:
    ctx.meta["steer_attempt"] = value


def _capture_generation(ctx: click.Context, _param: click.Parameter, value: str | None) -> None:
    ctx.meta["steer_generation"] = value


class _SteerCommand(DTCommand):
    """Expose the target-attempt fence without widening the command callback."""

    def get_params(self, ctx: click.Context) -> list[click.Parameter]:
        return [
            *super().get_params(ctx),
            click.Option(
                ["--attempt"],
                callback=_capture_attempt,
                expose_value=False,
                help="Refuse unless the session is this attempt; defaults to the attempt `live list` shows.",
            ),
            click.Option(
                ["--generation"],
                callback=_capture_generation,
                expose_value=False,
                help="Refuse unless the worker runs this generation; defaults to the located session's.",
            ),
        ]


@dataclass(frozen=True)
class _SendRequest:
    task: int
    text: str
    command_id: str
    wait: float
    json_output: bool
    new_turn: bool
    fence: FenceOverride | None = None
    pause: bool = False


class Command(TyperCommand):
    """Live sessions: list and inspect are passive; steer, follow-up, pause and resume are active."""

    def _out(self) -> IO[str]:
        return cast("IO[str]", self.stdout)

    def _err(self) -> IO[str]:
        return cast("IO[str]", self.stderr)

    def _exit(self, message: str, code: int) -> NoReturn:
        self._err().write(message)
        raise SystemExit(code)

    @command(name="list")
    def list_sessions(self, *, json_output: _JsonOption = False) -> None:
        """List every live session on this host's workers (passive)."""
        self.print_result = False
        client = LiveClient()
        try:
            rows = client.sessions()
        except LiveOfflineError as exc:
            self._exit(f"offline: {exc}\n", EXIT_OFFLINE)
        except LiveRefusedError as exc:
            self._exit(f"rejected ({exc.code}): {exc}\n", EXIT_REJECTED)
        emit(
            rows,
            json_output=json_output,
            out=self._out(),
            err=self._err(),
            human=lambda stream: _render_rows(rows, stream),
        )
        for name, reason in client.unreachable.items():
            self._err().write(f"unreachable worker {name}: {reason}\n")

    @command()
    def inspect(self, task: _TaskArgument, *, json_output: _JsonOption = False) -> None:
        """Show one live session's state, tool and progress without contacting the agent."""
        self.print_result = False
        self._err().write(f"{PASSIVE_LABEL}\n")
        try:
            facts = LiveClient().inspect(task)
        except LiveOfflineError as exc:
            self._exit(_offline_message(task, str(exc)), EXIT_OFFLINE)
        except LiveRefusedError as exc:
            self._exit(f"rejected ({exc.code}): {exc}\n", EXIT_REJECTED)
        emit(
            {"mode": "passive", **facts},
            json_output=json_output,
            out=self._out(),
            err=self._err(),
            human=lambda stream: _render_fields(facts, stream),
        )

    @command(cls=_SteerCommand)
    def steer(
        self,
        task: _TaskArgument,
        *,
        text: Annotated[str, typer.Option(help="The input, at most 16 KiB, delivered into the running turn.")] = "",
        command_id: Annotated[
            str, typer.Option(help="Idempotency key; resending it with the same text returns the first receipt.")
        ] = "",
        wait: Annotated[
            float, typer.Option(help="Seconds to wait for the agent's next safe boundary (at most 900).")
        ] = DEFAULT_STEER_WAIT_SECONDS,
        json_output: _JsonOption = False,
    ) -> None:
        """Send input into a running agent's current turn and print its receipt (active)."""
        text = text_or_stdin(text)
        meta = click.get_current_context().meta
        fence = FenceOverride(meta.get("steer_attempt"), meta.get("steer_generation"))
        self._send(_SendRequest(task, text, command_id, wait, json_output, new_turn=False, fence=fence))

    @command(name="follow-up")
    def follow_up(
        self,
        task: _TaskArgument,
        *,
        text: Annotated[str, typer.Option(help="The input for one new turn in an idle session (at most 16 KiB).")] = "",
        command_id: Annotated[str, typer.Option(help="Idempotency key; the same text returns the first receipt.")] = "",
        wait: Annotated[
            float, typer.Option(help="Seconds to wait for the new turn to start (at most 900).")
        ] = DEFAULT_STEER_WAIT_SECONDS,
        json_output: _JsonOption = False,
    ) -> None:
        """Start one new turn in a still-open idle session and print its receipt (active)."""
        text = text_or_stdin(text)
        self._send(_SendRequest(task, text, command_id, wait, json_output, new_turn=True))

    @command(cls=_SteerCommand)
    def pause(
        self,
        task: _TaskArgument,
        *,
        command_id: Annotated[
            str, typer.Option(help="Idempotency key; the same command returns the first receipt.")
        ] = "",
        wait: Annotated[
            float, typer.Option(help="Seconds to wait for the pause receipt (at most 900).")
        ] = DEFAULT_STEER_WAIT_SECONDS,
        by: Annotated[
            str, typer.Option(help="Who pauses it: your name, or the agent and session you run as. Default: the shell.")
        ] = "",
        json_output: _JsonOption = False,
    ) -> None:
        """Interrupt a running task and park it for an operator resume; the park names who paused it."""
        meta = click.get_current_context().meta
        fence = FenceOverride(meta.get("steer_attempt"), meta.get("steer_generation"))
        text = pause_text(by or shell_operator())
        self._send(_SendRequest(task, text, command_id, wait, json_output, new_turn=False, fence=fence, pause=True))

    @command()
    def resume(self, task: _TaskArgument, *, json_output: _JsonOption = False) -> None:
        """Release a task an operator paused so the loop claims it again (active)."""
        self.print_result = False
        self._err().write(f"{ACTIVE_LABEL}\n")
        try:
            receipt = LiveClient().resume(task)
        except LiveOfflineError as exc:
            self._exit(f"offline: {exc}\n", EXIT_OFFLINE)
        except LiveRefusedError as exc:
            receipt = {"task": task, "outcome": "rejected", "code": exc.code or "invalid_request", "mode": "active"}
            self._err().write(f"{exc}\n")
        except LiveDeliveryUnknownError as exc:
            receipt = {"task": task, "outcome": "unknown_delivery", "code": None, "mode": "active"}
            self._err().write(f"unknown_delivery: {exc}. `live inspect {task}` or the task list shows the state.\n")
        named = {**receipt, **_named(task)}
        emit(
            named,
            json_output=json_output,
            out=self._out(),
            err=self._err(),
            human=lambda stream: _render_fields(named, stream),
        )
        code = _EXIT_BY_OUTCOME.get(str(receipt.get("outcome")), EXIT_UNKNOWN_DELIVERY)
        if code:
            raise SystemExit(code)

    def _send(self, request: _SendRequest) -> None:
        self.print_result = False
        if not request.text:
            self._exit("--text is required\n", 2)
        self._err().write(f"{ACTIVE_LABEL}\n")
        command_id = request.command_id or uuid.uuid4().hex
        try:
            client = LiveClient()
            command = client.pause if request.pause else client.follow_up if request.new_turn else client.steer
            receipt = command(request.task, request.text, command_id=command_id, wait=request.wait, fence=request.fence)
        except LiveOfflineError as exc:
            self._exit(_offline_message(request.task, str(exc)), EXIT_OFFLINE)
        except LiveRefusedError as exc:
            receipt = self._local_receipt(request.task, command_id, "rejected", exc.code or "invalid_request")
            self._err().write(f"{exc}\n")
        except LiveDeliveryUnknownError as exc:
            receipt = self._local_receipt(request.task, command_id, "unknown_delivery", None)
            self._err().write(
                f"unknown_delivery for command {command_id}: {exc}. It may or may not have reached the agent; "
                f"never resend blindly — `live inspect {request.task}` shows whether the agent is still running.\n"
            )
        if request.new_turn and receipt["code"] in {"session_closed", "unknown_session"}:
            self._exit(_offline_message(request.task, receipt["code"] or "session closed"), EXIT_OFFLINE)
        if request.new_turn and receipt["code"] == "not_idle":
            self._err().write("The session is busy; use live steer for its current turn.\n")
        named = {**receipt, **_named(request.task)}
        emit(
            named,
            json_output=request.json_output,
            out=self._out(),
            err=self._err(),
            human=lambda stream: _render_fields(named, stream),
        )
        code = _EXIT_BY_OUTCOME.get(receipt["outcome"], EXIT_UNKNOWN_DELIVERY)
        if code:
            raise SystemExit(code)

    @staticmethod
    def _local_receipt(task: int, command_id: str, outcome: str, code: str | None) -> ReceiptPayload:
        return {
            "command_id": command_id,
            "task": task,
            "outcome": outcome,
            "code": code,
            "mode": "active",
            "accepted_at": None,
            "channel": None,
        }
