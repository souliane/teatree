"""Runtime readiness probes — verify a started worktree is actually serving.

A ``Probe`` wraps a ``check_fn`` that returns a ``ProbeResult``. Overlays
return a list of probes from ``OverlayBase.readiness_probes()``; the
``worktree ready`` and ``workspace ready`` CLI commands run them and exit
nonzero if any fails.

Two factory helpers cover the common cases — ``http_probe`` for HTTP
endpoints (with optional body and response-header assertions) and
``command_probe`` for shell-out checks. Overlays compose ad-hoc probes
inline by passing their own ``check_fn`` to ``Probe(...)`` directly.
"""

import shlex
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

import httpx

from teatree.backends.http_retry import SimpleRetryTransport, SleepFn
from teatree.utils.env import carrying_scope
from teatree.utils.run import CommandFailedError, TimeoutExpired, run_allowed_to_fail
from teatree.utils.thread_db import close_thread_db_connections

if TYPE_CHECKING:
    from collections.abc import Callable, Iterable, Mapping

    from django.core.management.base import BaseCommand

    from teatree.core.runners.base import RunnerResult

_BACKOFF_BASE_SECONDS = 0.5
_SLEEP: SleepFn = time.sleep
PROBE_WORKERS = 8


@dataclass(frozen=True, slots=True)
class ProbeResult:
    """Outcome of a single probe."""

    name: str
    passed: bool
    reason: str = ""
    evidence: str = ""

    def format(self) -> str:
        marker = "OK" if self.passed else "FAIL"
        body = self.reason or self.evidence
        return f"[{marker}] {self.name} — {body}" if body else f"[{marker}] {self.name}"


@dataclass(frozen=True, slots=True)
class Probe:
    """Runtime readiness probe.

    ``check_fn`` returns a ``ProbeResult``. ``Probe.check()`` calls it and
    converts any uncaught exception into a failed result so probe authors
    don't have to wrap each ``check_fn`` body in try/except.
    """

    name: str
    description: str
    check_fn: "Callable[[], ProbeResult]"

    def check(self) -> ProbeResult:
        try:
            return self.check_fn()
        except Exception as exc:  # noqa: BLE001 — probe authors shouldn't have to wrap
            return ProbeResult(
                name=self.name,
                passed=False,
                reason=f"{type(exc).__name__}: {exc}",
            )


@dataclass(frozen=True, slots=True)
class HTTPProbeSpec:
    """Configuration for an ``http_probe``.

    ``response_header_equals`` enables CORS round-trip assertions
    (``Access-Control-Allow-Origin`` reflected with the configured origin).

    ``retries`` is the number of *additional* attempts after the first. They
    cover a connect failure, a connect **or read** timeout, and a transient
    ``5xx``/``429`` — every shape a service still booting behind ``docker
    compose up`` produces. Backoff is bounded exponential, capped at
    ``MAX_BACKOFF_SECONDS``. A non-transient wrong status (a ``403`` where
    ``200`` is expected) is never retried and fails on the first attempt.
    """

    url: str
    expected_status: int = 200
    body_contains: str = ""
    response_header_equals: "Mapping[str, str] | None" = None
    request_headers: "Mapping[str, str] | None" = None
    timeout_seconds: float = 5.0
    retries: int = 5


@dataclass(frozen=True, slots=True)
class CommandProbeSpec:
    """Configuration for a ``command_probe``."""

    args: list[str] = field(default_factory=list)
    expected_exit_code: int = 0
    stdout_contains: str = ""
    timeout_seconds: float = 10.0
    env: "Mapping[str, str] | None" = None
    cwd: str = ""


def http_probe(*, name: str, description: str, spec: HTTPProbeSpec) -> Probe:
    """Build a probe that GETs ``spec.url`` and asserts the response."""

    def _check() -> ProbeResult:
        return _check_http(name, spec)

    return Probe(name=name, description=description, check_fn=_check)


def command_probe(*, name: str, description: str, spec: CommandProbeSpec) -> Probe:
    """Build a probe that runs ``spec.args`` and asserts exit code (and optional stdout)."""

    def _check() -> ProbeResult:
        return _check_command(name, spec)

    return Probe(name=name, description=description, check_fn=_check)


def _check_closing_connections(probe: "Probe") -> ProbeResult:
    """Run one probe on a pool worker, then close that worker's DB connections.

    An overlay-supplied ``check_fn`` may touch the ORM, which opens a thread-local
    Django connection on the pool worker that nothing else closes. See
    :mod:`teatree.utils.thread_db`; a no-op for a probe that never opened one.
    """
    try:
        return probe.check()
    finally:
        close_thread_db_connections()


def run_probes(probes: "Iterable[Probe]", *, max_workers: int | None = None) -> list[ProbeResult]:
    """Run probes concurrently. Result order matches input order."""
    probes_list = list(probes)
    if not probes_list:
        return []
    results: dict[int, ProbeResult] = {}
    workers = PROBE_WORKERS if max_workers is None else max_workers
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {pool.submit(carrying_scope(_check_closing_connections), p): i for i, p in enumerate(probes_list)}
        for fut in as_completed(futures):
            results[futures[fut]] = fut.result()
    return [results[i] for i in range(len(probes_list))]


@dataclass(frozen=True, slots=True)
class ProbeRunSummary:
    """Aggregate counts after running a probe batch."""

    total: int
    failures: int


def run_and_report_probes(
    probes: "Iterable[Probe]",
    *,
    write_line: "Callable[[str], None]",
    indent: str = "",
) -> ProbeRunSummary:
    """Run probes, format each result via ``write_line``, return a summary.

    Empty input returns ``ProbeRunSummary(0, 0)`` and writes nothing — the
    caller decides whether to print a "no probes" line or stay silent. The
    failure-count message and ``SystemExit`` belong to the caller too;
    different commands word the message and exit-condition differently.
    """
    results = run_probes(probes)
    for result in results:
        write_line(f"{indent}{result.format()}")
    failures = sum(1 for r in results if not r.passed)
    return ProbeRunSummary(total=len(results), failures=failures)


def report_or_exit(command: "BaseCommand", result: "RunnerResult", failure: str) -> None:
    """Print what a runner did; one that failed ends the command with *failure* and exit 1."""
    command.stdout.write(f"  {result.detail}")
    if not result.ok:
        command.stderr.write(f"  {failure}")
        raise SystemExit(1)


def _check_http(name: str, spec: HTTPProbeSpec) -> ProbeResult:
    evidence = f"GET {spec.url}"
    headers = dict(spec.request_headers or {})
    expected_headers = dict(spec.response_header_equals or {})
    transport = SimpleRetryTransport(
        env_prefix="T3_READINESS_HTTP",
        max_retries=spec.retries,
        backoff_base=_BACKOFF_BASE_SECONDS,
        sleep=_SLEEP,
    )
    attempts = 0

    def _attempt() -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return httpx.get(spec.url, headers=headers, timeout=spec.timeout_seconds)

    try:
        response = transport.run(_attempt, idempotent=True)
    except httpx.HTTPError as exc:
        plural = "" if attempts == 1 else "s"
        return ProbeResult(
            name=name,
            passed=False,
            reason=f"{type(exc).__name__}: {exc} (after {attempts} attempt{plural})",
            evidence=evidence,
        )
    status = response.status_code
    response_headers = response.headers  # httpx.Headers — case-insensitive lookup
    body = response.text

    if status != spec.expected_status:
        return ProbeResult(
            name=name,
            passed=False,
            reason=f"got status {status}, expected {spec.expected_status}",
            evidence=evidence,
        )
    if spec.body_contains and spec.body_contains not in body:
        return ProbeResult(
            name=name,
            passed=False,
            reason=f"body does not contain {spec.body_contains!r}",
            evidence=evidence,
        )
    for header, expected in expected_headers.items():
        actual = response_headers.get(header)
        if actual != expected:
            return ProbeResult(
                name=name,
                passed=False,
                reason=f"{header}={actual!r}, expected {expected!r}",
                evidence=evidence,
            )
    return ProbeResult(
        name=name,
        passed=True,
        reason=f"status {status}",
        evidence=evidence,
    )


def _check_command(name: str, spec: CommandProbeSpec) -> ProbeResult:
    if not spec.args:
        return ProbeResult(name=name, passed=False, reason="no command args")
    evidence = shlex.join(spec.args)
    env = dict(spec.env) if spec.env is not None else None
    try:
        result = run_allowed_to_fail(
            spec.args,
            expected_codes=None,
            env=env,
            cwd=spec.cwd or None,
            timeout=spec.timeout_seconds,
        )
    except TimeoutExpired:
        return ProbeResult(
            name=name,
            passed=False,
            reason=f"timed out after {spec.timeout_seconds}s",
            evidence=evidence,
        )
    except (CommandFailedError, OSError, ValueError) as exc:
        return ProbeResult(
            name=name,
            passed=False,
            reason=f"{type(exc).__name__}: {exc}",
            evidence=evidence,
        )
    if result.returncode != spec.expected_exit_code:
        return ProbeResult(
            name=name,
            passed=False,
            reason=f"exit {result.returncode}, expected {spec.expected_exit_code}",
            evidence=evidence,
        )
    if spec.stdout_contains and spec.stdout_contains not in result.stdout:
        return ProbeResult(
            name=name,
            passed=False,
            reason=f"stdout does not contain {spec.stdout_contains!r}",
            evidence=evidence,
        )
    return ProbeResult(
        name=name,
        passed=True,
        reason=f"exit {result.returncode}",
        evidence=evidence,
    )


__all__ = [
    "CommandProbeSpec",
    "HTTPProbeSpec",
    "Probe",
    "ProbeResult",
    "ProbeRunSummary",
    "command_probe",
    "http_probe",
    "run_and_report_probes",
    "run_probes",
]
