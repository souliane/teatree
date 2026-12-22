"""Fail a test that leaves a thread, reaches a live forge, runs a real database client or sleeps on a back-off.

A session that leaks fails too.
"""

import gc
import multiprocessing
import os
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any, NoReturn

import httpcore
import httpx
import pytest

from teatree.backends.http_retry import BoundedRetryTransport
from teatree.utils.forge import forge_from_host


def _parked_pool_workers() -> set[int]:
    # The interpreter's atexit hook wakes a pool worker idle in its queue; only a worker mid-job pins exit.
    return {
        ident
        for ident, frame in sys._current_frames().items()
        if frame.f_globals.get("__name__") == "concurrent.futures.thread" and frame.f_code.co_name == "_worker"
    }


def _described(thread: threading.Thread) -> str:
    return f"thread {thread.name} target={getattr(getattr(thread, '_target', None), '__qualname__', None)}"


PLUGIN_NAME = "session-resource-guard"


def register(config: pytest.Config) -> None:
    """The one registration the test session (tests/) makes of this module as its plugin."""
    config.pluginmanager.register(sys.modules[__name__], PLUGIN_NAME)


# A thread still finishing its last step is given this long to end before its test is failed for it.
_TEARDOWN_GRACE_SECONDS = 2.0


class ThreadOutlivedItsTestError(AssertionError):
    def __init__(self, threads: list[threading.Thread]) -> None:
        super().__init__(
            "this test left threads running, which every later test in the same process then shares: "
            + ", ".join(_described(thread) for thread in threads)
            + ". Stop and join them before the test ends."
        )


@pytest.fixture(autouse=True)
def _no_thread_outlives_its_test() -> Iterator[None]:
    before = set(threading.enumerate())
    yield
    started = [thread for thread in threading.enumerate() if thread not in before]
    deadline = time.monotonic() + _TEARDOWN_GRACE_SECONDS
    for thread in started:
        if thread.ident not in _parked_pool_workers():
            thread.join(max(0.0, deadline - time.monotonic()))
    parked = _parked_pool_workers()
    if left := [thread for thread in started if thread.is_alive() and thread.ident not in parked]:
        raise ThreadOutlivedItsTestError(left)


def _sleeps_on_the_default_clock(sleep: Callable[[float], None]) -> bool:
    # The overlay session wraps time.sleep, so a transport's default and this module's own import can be two functions.
    return getattr(sleep, "__module__", None) == "time"


type _ResolvedAddress = tuple[
    socket.AddressFamily,
    socket.SocketKind,
    int,
    str,
    tuple[str, int] | tuple[str, int, int, int] | tuple[int, bytes],
]


class ForgeReachedError(AssertionError):
    def __init__(self, nodeid: str, attempts: list[str]) -> None:
        super().__init__(
            f"{nodeid} reached {' and '.join(attempts)}. Fake the forge at its seam (httpx.MockTransport, "
            "tests/_forge_server.py, a client stub) and inject sleep= into a retrying client."
        )


_forge_request_in_flight: ContextVar[str | None] = ContextVar("forge_request_in_flight", default=None)


@contextmanager
def _forge_request(host: str) -> Generator[None]:
    token = _forge_request_in_flight.set(host if forge_from_host(host) else None)
    try:
        yield
    finally:
        _forge_request_in_flight.reset(token)


@pytest.fixture(autouse=True)
def _forge_attempts(request: pytest.FixtureRequest) -> Iterator[list[str]]:
    attempts: list[str] = []
    failed_before = request.session.testsfailed
    yield attempts
    if attempts and request.session.testsfailed == failed_before:
        raise ForgeReachedError(request.node.nodeid, attempts)


def _refuse(nodeid: str, attempts: list[str], attempt: str) -> NoReturn:
    attempts.append(attempt)
    raise ForgeReachedError(nodeid, [attempt])


@pytest.fixture(autouse=True)
def _no_live_forge(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, _forge_attempts: list[str]) -> None:
    real_lookup = socket.getaddrinfo
    real_handle = httpx.HTTPTransport.handle_request
    real_handle_async = httpx.AsyncHTTPTransport.handle_async_request
    real_connect = httpcore.SyncBackend.connect_tcp
    real_connect_async = httpcore.AnyIOBackend.connect_tcp

    def refuse_a_forge_request_in_flight() -> None:
        if (host := _forge_request_in_flight.get()) is not None:
            _refuse(request.node.nodeid, _forge_attempts, f"a connection to {host}")

    def guarded_lookup(
        host: str | bytes | None, port: str | int | None, *args: int, **kwargs: int
    ) -> list[_ResolvedAddress]:
        if forge_from_host(os.fsdecode(host or "")):
            _refuse(request.node.nodeid, _forge_attempts, f"a connection to {os.fsdecode(host)}:{port}")
        return real_lookup(host, port, *args, **kwargs)

    def guarded_handle(transport: httpx.HTTPTransport, outgoing: httpx.Request) -> httpx.Response:
        with _forge_request(outgoing.url.host):
            return real_handle(transport, outgoing)

    async def guarded_handle_async(transport: httpx.AsyncHTTPTransport, outgoing: httpx.Request) -> httpx.Response:
        with _forge_request(outgoing.url.host):
            return await real_handle_async(transport, outgoing)

    def guarded_connect(backend: httpcore.SyncBackend, *args: object, **kwargs: object) -> httpcore.NetworkStream:
        refuse_a_forge_request_in_flight()
        return real_connect(backend, *args, **kwargs)

    async def guarded_connect_async(
        backend: httpcore.AnyIOBackend, *args: object, **kwargs: object
    ) -> httpcore.AsyncNetworkStream:
        refuse_a_forge_request_in_flight()
        return await real_connect_async(backend, *args, **kwargs)

    # Behind a proxy a lookup sees only the proxy's host, so the request in flight refuses the connection it opens.
    monkeypatch.setattr(socket, "getaddrinfo", guarded_lookup)
    monkeypatch.setattr(httpx.HTTPTransport, "handle_request", guarded_handle)
    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", guarded_handle_async)
    monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", guarded_connect)
    monkeypatch.setattr(httpcore.AnyIOBackend, "connect_tcp", guarded_connect_async)


@pytest.fixture(autouse=True)
def _no_real_back_off(
    request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch, _forge_attempts: list[str]
) -> None:
    real_sleep_for = BoundedRetryTransport._sleep_for

    def guarded_sleep_for(transport: BoundedRetryTransport, seconds: float) -> None:
        if _sleeps_on_the_default_clock(transport._sleep) and seconds > 0:
            _refuse(request.node.nodeid, _forge_attempts, f"a retry back-off of {seconds:g}s on the real clock")
        real_sleep_for(transport, seconds)

    monkeypatch.setattr(BoundedRetryTransport, "_sleep_for", guarded_sleep_for)


# A test's stand-in client sits on a PATH of its own, so only these, found on the session's PATH, reach the server.
_DATABASE_CLIENTS = frozenset({"dropdb", "psql"})
_REAL_DATABASE_CLIENTS = frozenset(Path(found).absolute() for found in map(shutil.which, _DATABASE_CLIENTS) if found)


class DatabaseClientReachedError(AssertionError):
    def __init__(self, nodeid: str, clients: list[str]) -> None:
        super().__init__(
            f"{nodeid} ran the real {' and '.join(clients)}, which acts on the test database server. Fake it at "
            "the run seam (teatree.utils.run) or put a stand-in on the test's own PATH."
        )


def _real_database_client(
    args: str | bytes | os.PathLike[str] | list[str], *, shell: bool, executable: str | None, env: dict[str, str] | None
) -> str | None:
    first = args if isinstance(args, str | bytes | os.PathLike) else next(iter(args), "")
    program = os.fsdecode(executable or first)
    if shell and not executable:
        program = next(iter(shlex.split(program)), "")
    if Path(program).name not in _DATABASE_CLIENTS:
        return None
    found = shutil.which(program, path=(os.environ if env is None else env).get("PATH"))
    return found if found is not None and Path(found).absolute() in _REAL_DATABASE_CLIENTS else None


def _source_caller() -> str:
    """The teatree source lines on the stack, so a refusal the caller swallowed still names its origin."""
    source = f"{os.sep}src{os.sep}teatree{os.sep}"
    lines = [
        f"{frame.filename.rpartition(source)[2]}:{frame.lineno}"
        for frame in traceback.extract_stack()
        if source in frame.filename
    ]
    return f" from {' > '.join(lines[-5:])}" if lines else ""


def _real_worker(args: str | bytes | os.PathLike[str] | list[str]) -> bool:
    return (
        isinstance(args, list | tuple)
        and len(args) >= 2
        and isinstance(args[0], str | bytes | os.PathLike)
        and Path(os.fsdecode(args[0])).name == "t3"
        and args[1] == "worker"
    )


# These hold private throwaway databases, and the restore they test is the real client acting on them.
_OWN_DATABASE_FIXTURES = frozenset({"schema_guard_alias"})


@pytest.fixture(autouse=True)
def _no_refused_process(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No test spawns a real ``t3 worker``, nor a real database client outside its own throwaway databases."""
    own_databases = bool(_OWN_DATABASE_FIXTURES & set(request.fixturenames))
    reached: list[str] = []
    real_init = subprocess.Popen.__init__

    def guarded_init(popen: subprocess.Popen[bytes], args: list[str], *rest: object, **kwargs: Any) -> None:
        if _real_worker(args):
            pytest.fail("test attempted to spawn a real t3 worker", pytrace=False)
        client = _real_database_client(
            args, shell=bool(kwargs.get("shell")), executable=kwargs.get("executable"), env=kwargs.get("env")
        )
        if client is not None and not own_databases:
            reached.append(f"{client}{_source_caller()}")
            raise DatabaseClientReachedError(request.node.nodeid, reached[-1:])
        real_init(popen, args, *rest, **kwargs)

    monkeypatch.setattr(subprocess.Popen, "__init__", guarded_init)
    failed_before = request.session.testsfailed
    yield
    if reached and request.session.testsfailed == failed_before:
        raise DatabaseClientReachedError(request.node.nodeid, reached)


def _live_resources() -> list[str]:
    parked = _parked_pool_workers()
    threads = [
        thread
        for thread in threading.enumerate()
        if thread is not threading.main_thread() and not thread.daemon and thread.ident not in parked
    ]
    children = [child for child in multiprocessing.active_children() if child.is_alive() and not child.daemon]
    popens = [obj for obj in gc.get_objects() if issubclass(type(obj), subprocess.Popen) and obj.poll() is None]
    leaks = [_described(thread) for thread in threads]
    leaks.extend(f"process {child.name} pid={child.pid}" for child in children)
    for proc in popens:
        command = proc.args[0] if isinstance(proc.args, (list, tuple)) else proc.args
        leaks.append(f"process {Path(str(command)).name} pid={proc.pid}")
    return leaks


@pytest.hookimpl(trylast=True)
def pytest_sessionfinish(session: pytest.Session) -> None:
    """Report this process's leaks and mark a worker failure for xdist."""
    config = session.config
    if not hasattr(config, "workerinput") and getattr(config.option, "numprocesses", 0):
        return
    leaks = _live_resources()
    if not leaks:
        return
    message = "pytest teardown leaked non-daemon resources: " + ", ".join(leaks)
    session.exitstatus = pytest.ExitCode.TESTS_FAILED
    if hasattr(config, "workeroutput"):
        workeroutput: dict[str, Any] = config.workeroutput
        workeroutput["shouldfail"] = message
        workeroutput["resource_leaks"] = message
        return
    reporter = config.pluginmanager.get_plugin("terminalreporter")
    if reporter is None:
        sys.stderr.write(f"{message}\n")
        sys.stderr.flush()
    else:
        reporter.write_line(message, red=True)


@pytest.hookimpl(optionalhook=True)
def pytest_testnodedown(node: Any) -> None:
    """Name the leaking worker in controller output."""
    message = getattr(node, "workeroutput", {}).get("resource_leaks")
    if message:
        sys.stderr.write(f"[{node.gateway.id}] {message}\n")
        sys.stderr.flush()
