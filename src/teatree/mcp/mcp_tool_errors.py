import functools
import inspect
import logging
from collections.abc import Awaitable, Callable, Iterator
from contextlib import contextmanager
from typing import TypeGuard

from mcp.server.mcpserver.exceptions import ResourceError, ToolError
from mcp.shared.exceptions import MCPError

from teatree.utils.command_redaction import scrub

logger = logging.getLogger(__name__)

type Handler = Callable[..., object]
type AsyncHandler = Callable[..., Awaitable[object]]

MAX_MESSAGE_CHARACTERS = 1000

# What mcp already hands to the caller as written; every other exception reaches it as "Error executing tool <name>".
_ANTICIPATED = (ToolError, ResourceError, MCPError)


def describe(exc: BaseException) -> str:
    kind = type(exc)
    name = kind.__qualname__ if kind.__module__ == "builtins" else f"{kind.__module__}.{kind.__qualname__}"
    message = scrub(str(exc))[:MAX_MESSAGE_CHARACTERS].strip()
    return f"{name}: {message}" if message else name


@contextmanager
def _surfacing(name: str) -> Iterator[None]:
    try:
        yield
    except _ANTICIPATED:
        raise
    except Exception as exc:
        logger.exception("MCP tool %s failed", name)
        raise ToolError(describe(exc)) from exc


def _is_async(handler: Handler) -> TypeGuard[AsyncHandler]:
    return inspect.iscoroutinefunction(handler) or inspect.iscoroutinefunction(handler.__call__)


def surface_cause(handler: Handler, name: str) -> Handler:
    if _is_async(handler):

        @functools.wraps(handler)
        async def surfaced_async(*args: object, **kwargs: object) -> object:
            with _surfacing(name):
                return await handler(*args, **kwargs)

        return surfaced_async

    @functools.wraps(handler)
    def surfaced(*args: object, **kwargs: object) -> object:
        with _surfacing(name):
            return handler(*args, **kwargs)

    return surfaced
