# test-path: cross-cutting — tests the session resource guard in tests/_session_resource_guard.py.
"""The session resource guard must fail the controller for worker leaks."""

import os
import subprocess
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from tests._session_resource_guard import _live_resources, pytest_testnodedown

_CORE = Path(__file__).resolve().parents[1]


_CLEAN_BODY = """
def test_resource_probe():
    assert True
"""

_LEAKING_THREAD_BODY = """
import threading


def test_resource_probe():
    threading.Thread(target=lambda: threading.Event().wait(10), name="leaky-probe").start()
"""

_LEFT_DAEMON_LOOP_BODY = """
import threading


def test_starts_a_loop():
    threading.Thread(target=lambda: threading.Event().wait(10), name="left-loop", daemon=True).start()


def test_bystander():
    assert True
"""

_THREAD_ENDING_ON_ITS_OWN_BODY = """
import threading


def test_resource_probe():
    threading.Thread(target=lambda: threading.Event().wait(0.3), name="short-lived", daemon=True).start()
"""

_PARKED_ASGIREF_WORKER_BODY = """
import asyncio

from asgiref.sync import sync_to_async


def test_resource_probe():
    assert asyncio.run(sync_to_async(int, thread_sensitive=True)("1")) == 1
"""

_BUSY_POOL_WORKER_BODY = """
import threading
import time
from concurrent.futures import ThreadPoolExecutor

POOL = ThreadPoolExecutor(max_workers=1, thread_name_prefix="busy-pool")


def test_resource_probe():
    job = POOL.submit({job})
    deadline = time.monotonic() + 5
    while not job.running() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert job.running()
"""


_FORGE_READ_BODY = """
import httpx

from teatree.backends.http_retry import SimpleRetryTransport


def test_resource_probe():
    SimpleRetryTransport(env_prefix="PROBE").run(
        lambda: httpx.get("https://gitlab.com/api/v4/projects"), idempotent=True
    )
"""

_ASYNC_FORGE_READ_BODY = """
import asyncio

import httpx


async def read_forge():
    async with httpx.AsyncClient() as client:
        await client.get("https://gitlab.com/api/v4/projects")


def test_resource_probe():
    asyncio.run(read_forge())
"""

_SWALLOWED_FORGE_READ_BODY = """
import httpx


def test_resource_probe():
    try:
        httpx.get("https://gitlab.com/api/v4/projects")
    except Exception:
        pass
"""

_RAW_FORGE_LOOKUP_BODY = """
import socket


def test_resource_probe():
    socket.getaddrinfo("gitlab.com", 443)
"""

_LOOPBACK_READ_BODY = """
import httpx

from tests._forge_server import forge_server


def test_resource_probe():
    with forge_server() as server:
        assert httpx.get(f"{server.base}/projects", trust_env=False).status_code == 200
"""

_IN_MEMORY_NETWORK_FORGE_READ_BODY = """
import httpcore
import httpx


def test_resource_probe():
    answer = b"HTTP/1.1 200 OK\\r\\nContent-Length: 2\\r\\nConnection: close\\r\\n\\r\\n[]"
    transport = httpx.HTTPTransport()
    transport._pool = httpcore.ConnectionPool(network_backend=httpcore.MockBackend([answer]))
    with httpx.Client(transport=transport) as client:
        assert client.get("https://gitlab.com/api/v4/projects").status_code == 200
"""

_DEFAULT_CLOCK_BACK_OFF_BODY = """
import httpx

from teatree.backends.http_retry import SimpleRetryTransport


def test_resource_probe():
    SimpleRetryTransport(env_prefix="PROBE").run(lambda: httpx.Response(503), idempotent=True)
"""

_INJECTED_CLOCK_BACK_OFF_BODY = """
import httpx

from teatree.backends.http_retry import SimpleRetryTransport


def test_resource_probe():
    transport = SimpleRetryTransport(env_prefix="PROBE", sleep=lambda seconds: None)
    assert transport.run(lambda: httpx.Response(503), idempotent=True).status_code == 503
"""

_AMBIENT_PROXY = {"HTTPS_PROXY": "http://factory-egress:3128", "https_proxy": "http://factory-egress:3128"}

_PROXY_SEEN_BY_SUBPROCESS_BODY = """
import subprocess
import sys


def test_resource_probe():
    child = subprocess.run(
        [sys.executable, "-c", "import os; print(os.environ.get('HTTPS_PROXY', ''))"],
        capture_output=True,
        text=True,
        check=True,
    )
    assert child.stdout.strip() == "http://factory-egress:3128"
"""

_REAL_DATABASE_CLIENT_BODY = """
import subprocess


def test_resource_probe():
    subprocess.run({command}, shell={through_shell}, check=False)
"""

_SWALLOWED_DATABASE_CLIENT_BODY = """
import subprocess


def test_resource_probe():
    try:
        subprocess.run(["dropdb", "wt_probe"], check=False)
    except AssertionError:
        pass
"""

_STAND_IN_DATABASE_CLIENT_BODY = """
import os
import subprocess


def test_resource_probe(tmp_path):
    stand_in = tmp_path / "psql"
    stand_in.write_text("#!/bin/sh\\nexit 0\\n")
    stand_in.chmod(0o755)
    env = os.environ | {"PATH": f"{tmp_path}{os.pathsep}{os.environ['PATH']}"}
    assert subprocess.run(["psql", "-c", "select 1"], env=env, check=False).returncode == 0
"""


def _session_with_a_database_client(tmp_path: Path) -> dict[str, str]:
    """A session whose PATH carries a dropdb and a psql that leave a mark when they run, as the real ones would act."""
    clients = tmp_path / "pg-bin"
    clients.mkdir()
    for name in ("dropdb", "psql"):
        client = clients / name
        client.write_text(f'#!/bin/sh\ntouch "{tmp_path}/{name}-ran"\n', encoding="utf-8")
        client.chmod(0o755)
    return {"PATH": f"{clients}{os.pathsep}{os.environ['PATH']}"}


def _run_probe(tmp_path: Path, body: str, extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    probe = tmp_path / "test_resource_probe.py"
    probe.write_text(body, encoding="utf-8")
    env = os.environ.copy() | (extra_env or {})
    env["PYTHONPATH"] = os.pathsep.join((str(_CORE), env.get("PYTHONPATH", "")))
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "pytest",
            "-p",
            "xdist",
            "-p",
            "tests._session_resource_guard",
            "-n",
            "2",
            "-q",
            str(probe),
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def test_worker_leak_fails_controller_and_names_thread(tmp_path: Path) -> None:
    result = _run_probe(tmp_path, _LEAKING_THREAD_BODY)
    assert result.returncode != 0, result.stdout + result.stderr
    assert "leaky-probe" in result.stdout + result.stderr


def test_a_daemon_thread_left_running_fails_the_test_that_started_it_and_no_other(tmp_path: Path) -> None:
    result = _run_probe(tmp_path, _LEFT_DAEMON_LOOP_BODY)
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "ERROR test_resource_probe.py::test_starts_a_loop" in output
    assert "thread left-loop" in output
    assert "2 passed, 1 error" in output


def test_a_thread_that_ends_on_its_own_shortly_after_the_test_is_not_a_leak(tmp_path: Path) -> None:
    result = _run_probe(tmp_path, _THREAD_ENDING_ON_ITS_OWN_BODY)
    assert result.returncode == 0, result.stdout + result.stderr


def test_clean_workers_exit_zero(tmp_path: Path) -> None:
    result = _run_probe(tmp_path, _CLEAN_BODY)
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_parked_pool_worker_does_not_block_exit_so_it_is_not_a_leak(tmp_path: Path) -> None:
    result = _run_probe(tmp_path, _PARKED_ASGIREF_WORKER_BODY)
    assert result.returncode == 0, result.stdout + result.stderr


@pytest.mark.parametrize(
    "job",
    ["lambda: threading.Event().wait(10)", "time.sleep, 10"],
    ids=["python-job", "c-callable-job"],
)
def test_a_pool_worker_still_running_a_job_is_a_leak(tmp_path: Path, job: str) -> None:
    result = _run_probe(tmp_path, _BUSY_POOL_WORKER_BODY.format(job=job))
    assert result.returncode != 0, result.stdout + result.stderr
    assert "busy-pool_0" in result.stdout + result.stderr


@pytest.mark.parametrize("body", [_FORGE_READ_BODY, _ASYNC_FORGE_READ_BODY], ids=["sync", "async"])
def test_a_forge_read_fails_the_test_that_made_it_even_behind_an_ambient_proxy(tmp_path: Path, body: str) -> None:
    result = _run_probe(tmp_path, body, _AMBIENT_PROXY)
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "test_resource_probe.py::test_resource_probe reached a connection to gitlab.com" in output
    assert "1 failed in" in output


def test_a_subprocess_started_by_a_test_still_sees_the_ambient_proxy(tmp_path: Path) -> None:
    result = _run_probe(tmp_path, _PROXY_SEEN_BY_SUBPROCESS_BODY, _AMBIENT_PROXY)
    assert result.returncode == 0, result.stdout + result.stderr


def test_a_forge_read_swallowed_by_the_caller_still_fails_the_test_at_teardown(tmp_path: Path) -> None:
    result = _run_probe(tmp_path, _SWALLOWED_FORGE_READ_BODY)
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "ERROR test_resource_probe.py::test_resource_probe" in output
    assert "reached a connection to gitlab.com" in output
    assert "1 passed, 1 error" in output


def test_a_forge_lookup_by_a_client_other_than_httpx_fails_the_test_that_made_it(tmp_path: Path) -> None:
    result = _run_probe(tmp_path, _RAW_FORGE_LOOKUP_BODY)
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "test_resource_probe.py::test_resource_probe reached a connection to gitlab.com:443" in output
    assert "1 failed in" in output


def test_a_default_clock_retry_back_off_fails_the_test_that_would_have_slept(tmp_path: Path) -> None:
    result = _run_probe(tmp_path, _DEFAULT_CLOCK_BACK_OFF_BODY)
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "test_resource_probe.py::test_resource_probe reached a retry back-off of 0.5s on the real clock" in output
    assert "1 failed in" in output


@pytest.mark.parametrize(
    "body",
    [_LOOPBACK_READ_BODY, _INJECTED_CLOCK_BACK_OFF_BODY, _IN_MEMORY_NETWORK_FORGE_READ_BODY],
    ids=["loopback-read", "injected-sleep", "in-memory-network"],
)
def test_a_loopback_read_an_injected_clock_and_an_in_memory_network_pass_the_guard(tmp_path: Path, body: str) -> None:
    result = _run_probe(tmp_path, body)
    assert result.returncode == 0, result.stdout + result.stderr


def test_guard_is_registered_from_conftest(pytestconfig: pytest.Config) -> None:
    assert pytestconfig.pluginmanager.get_plugin("session-resource-guard") is not None


def test_crashed_worker_without_output_does_not_hide_its_failure() -> None:
    pytest_testnodedown(SimpleNamespace())


def test_resource_scan_does_not_evaluate_lazy_objects() -> None:
    class LazyObject:
        @property
        def __class__(self) -> type:
            message = "lazy object was evaluated"
            raise RuntimeError(message)

    with (
        patch("tests._session_resource_guard.gc.get_objects", return_value=[LazyObject()]),
        patch("tests._session_resource_guard.threading.enumerate", return_value=[threading.main_thread()]),
        patch("tests._session_resource_guard.multiprocessing.active_children", return_value=[]),
    ):
        assert _live_resources() == []


@pytest.mark.parametrize(
    ("body", "client"),
    [
        (_REAL_DATABASE_CLIENT_BODY.format(command='["dropdb", "wt_probe"]', through_shell=False), "dropdb"),
        (_REAL_DATABASE_CLIENT_BODY.format(command="\"psql -c 'select 1'\"", through_shell=True), "psql"),
    ],
    ids=["argument-list", "shell-line"],
)
def test_a_real_database_client_never_runs_and_fails_the_test_that_started_it(
    tmp_path: Path, body: str, client: str
) -> None:
    result = _run_probe(tmp_path, body, _session_with_a_database_client(tmp_path))
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "test_resource_probe.py::test_resource_probe ran the real" in output
    assert "1 failed in" in output
    assert not (tmp_path / f"{client}-ran").exists()


def test_a_real_database_client_swallowed_by_the_caller_still_fails_the_test_at_teardown(tmp_path: Path) -> None:
    result = _run_probe(tmp_path, _SWALLOWED_DATABASE_CLIENT_BODY, _session_with_a_database_client(tmp_path))
    output = result.stdout + result.stderr
    assert result.returncode != 0, output
    assert "1 passed, 1 error" in output
    assert not (tmp_path / "dropdb-ran").exists()


def test_a_stand_in_client_on_the_tests_own_path_runs(tmp_path: Path) -> None:
    result = _run_probe(tmp_path, _STAND_IN_DATABASE_CLIENT_BODY, _session_with_a_database_client(tmp_path))
    assert result.returncode == 0, result.stdout + result.stderr
    assert not (tmp_path / "psql-ran").exists()


def test_the_spawn_refusals_have_one_home() -> None:
    needle = "Popen, " + '"__init__"'
    patching = {
        path.relative_to(_CORE / "tests").as_posix()
        for path in (_CORE / "tests").rglob("*.py")
        if needle in path.read_text(encoding="utf-8")
    }
    assert patching == {"_session_resource_guard.py", "_session_opt_in_env.py", "_session_opt_in_kit.py"}
