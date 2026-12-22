import importlib
import logging
import os
import sysconfig
import time
import traceback
from collections.abc import Callable, Sequence
from functools import cache, wraps
from typing import Self

import httpx

from teatree.utils.thread_db import in_write_window
from teatree.utils.throttled_log import warn_throttled

logger = logging.getLogger(__name__)
subprocess = importlib.import_module("subprocess")
LIBRARY_ROOTS = tuple({sysconfig.get_path(name) for name in ("stdlib", "platstdlib", "purelib", "platlib")})


class WriteWindowIOError(RuntimeError):
    def __init__(self, kind: str) -> None:
        super().__init__(f"I/O inside write window: {kind}")


def is_library_frame(frame: traceback.FrameSummary) -> bool:
    return frame.filename.startswith(LIBRARY_ROOTS)


def innermost_application_frame(
    frames: Sequence[traceback.FrameSummary], *, skipping: str = ""
) -> traceback.FrameSummary:
    return next(
        (frame for frame in reversed(frames) if frame.filename != skipping and not is_library_frame(frame)), frames[-1]
    )


def check(kind: str) -> None:
    mode = os.environ.get("FACTORY_WRITE_GUARD", "warn")
    if mode == "off" or not in_write_window():
        return
    if mode == "raise":
        raise WriteWindowIOError(kind)
    stack = traceback.extract_stack()[:-2]
    site = innermost_application_frame(stack, skipping=__file__)
    warn_throttled(
        logger,
        f"write-window:{kind}:{site.filename}:{site.lineno}",
        "I/O inside write window: %s\n%s",
        kind,
        "".join(traceback.format_list(stack)),
    )


def guarded[**P, R](function: Callable[P, R], kind: str) -> Callable[P, R]:
    @wraps(function)
    def call(*args: P.args, **kwargs: P.kwargs) -> R:
        check(kind)
        return function(*args, **kwargs)

    return call


class GuardedPopen[T: (str, bytes)](subprocess.Popen[T]):
    def __new__(cls, *_args: object, **_kwargs: object) -> Self:
        check("subprocess")
        return super().__new__(cls)


@cache
def install() -> None:
    for owner, name, value in (
        (subprocess, "Popen", GuardedPopen),
        (httpx.Client, "send", guarded(httpx.Client.send, "httpx")),
        (time, "sleep", guarded(time.sleep, "sleep")),
    ):
        setattr(owner, name, value)
