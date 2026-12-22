"""Management-command runners for the teatree-own MCP write tools.

Carved out of ``write_tools.py`` to hold that handler module under the 500-LOC
module-health cap. Each runner invokes ``django.core.management.call_command``
— the literal CLI code path every write handler routes through — and converts
the CLI's ``SystemExit`` / ``typer.Exit`` primitive into a structured
``RuntimeError`` so an MCPServer tool call is never crashed by it.
"""

import contextlib
import io
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any

import typer
from django.core.management import call_command
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.mcpserver.tools.base import Tool as RegisteredTool
from mcp.server.mcpserver.utilities.func_metadata import ArgModelBase
from mcp.types import ToolAnnotations

from teatree.utils.machine_json import last_json_object
from teatree.utils.stdin_text import argv_reads_stdin, is_stdin

STDIN_OVER_MCP = "'-' reads standard input on the command line; over MCP pass the text itself"

WRITE = ToolAnnotations(read_only_hint=False, destructive_hint=False)


@dataclass(frozen=True)
class WriteTool:
    """One teatree-own MCP tool row: name, async handler, hint, and the gated seam it wraps (blank for a read)."""

    name: str
    handler: Callable[..., Awaitable[Any]]
    annotations: ToolAnnotations
    seam: str
    input_model: type[ArgModelBase] | None = None

    def native_tool(self) -> RegisteredTool:
        tool = RegisteredTool.from_function(self.handler, name=self.name, annotations=self.annotations)
        if self.input_model is None:
            return tool
        metadata = tool.fn_metadata.model_copy(update={"arg_model": self.input_model})
        return tool.model_copy(
            update={"parameters": self.input_model.model_json_schema(by_alias=True), "fn_metadata": metadata}
        )


def run_command(command: str, *args: object, **kwargs: object) -> object:
    """Run a management command as the CLI does, but surface its error primitive.

    The wrapped commands signal input errors with ``SystemExit`` / ``typer.Exit``
    — a ``BaseException``. MCPServer only converts ``Exception`` to a structured
    ``ToolError``, so an unguarded exit would crash the whole tool call instead of
    returning the documented refusal. Capture both of the command's streams, never
    ``sys.stdout`` (on ``t3 mcp serve`` that is the JSON-RPC channel), and re-raise as
    a ``ToolError`` so the full refusal text reaches the caller.
    """
    from teatree.core.machine_output import call_command_streamed

    _refuse_stdin_dash(args, kwargs.values())
    out = io.StringIO()
    err = io.StringIO()
    try:
        return call_command_streamed(command, *args, stream=out, stderr=err, **kwargs)
    except (SystemExit, typer.Exit) as exc:
        code = getattr(exc, "code", None)
        if code is None:
            code = getattr(exc, "exit_code", 1)
        message = err.getvalue().strip() or out.getvalue().strip() or f"command failed (exit {code})"
        raise ToolError(message) from exc


def run_emitting_command(command: str, *args: object, **kwargs: object) -> dict[str, Any]:
    """Run a command that reports its verdict via one JSON line + ``SystemExit``.

    ``review_request_post`` prints a single machine-legible JSON dict
    (``action`` ∈ post/draft/suppress/refused) to stdout and terminates via
    ``SystemExit`` (0 for post/draft/suppress, 2 for refused). Capture stdout and
    return the parsed verdict — the ``action`` field carries the outcome, so the
    exit code is not needed. Surface stderr as a ``ToolError`` when
    the command emitted no JSON (so an MCPServer tool call is never crashed by the
    ``SystemExit`` primitive the CLI uses).
    """
    _refuse_stdin_dash(args, kwargs.values())
    out = io.StringIO()
    err = io.StringIO()
    # The command's own streams, never ``sys.stdout``: one server's calls overlap, and that one is the process's.
    with contextlib.suppress(SystemExit, typer.Exit):
        call_command(command, *args, stdout=out, stderr=err, **kwargs)
    payload = last_json_object(out.getvalue())
    if payload is not None:
        return payload
    message = err.getvalue().strip() or out.getvalue().strip() or f"{command} produced no machine-readable output"
    raise ToolError(message)


def _refuse_stdin_dash(argv: tuple[object, ...], values: Iterable[object]) -> None:
    # On ``t3 mcp serve`` standard input is the JSON-RPC channel.
    words = [word for word in argv if isinstance(word, str)]
    if argv_reads_stdin(words) or any(isinstance(value, str) and is_stdin(value) for value in values):
        raise ToolError(STDIN_OVER_MCP)
