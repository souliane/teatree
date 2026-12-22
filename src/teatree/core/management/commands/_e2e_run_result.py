"""Read the runner's execution totals while its output streams to the operator."""

import json
import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from tempfile import TemporaryDirectory

from teatree.core.management.commands._playwright_reporter import add_counts_reporter
from teatree.core.models.e2e_blocked_outside import ENVIRONMENT_CAUSE, browser_environment_fault
from teatree.utils.env import environ
from teatree.utils.junit import read_junit_cases
from teatree.utils.run import CommandFailedError, run_streamed

_ANSI = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_COUNT = re.compile(r"(\d+) (passed|failed|skipped|did not run|flaky|interrupted|errors?|xfailed|xpassed)\b")
_PYTEST_START = re.compile(r"collected (\d+) items?\b")
_XDIST_START = re.compile(r"\d+ workers? \[(\d+) items?\]")
_PYTEST_END = re.compile(r"^\d+ .+ in \d+(?:\.\d+)?s(?: \([\d:]+\))?$")


class BrowserRunExit(SystemExit):
    def __init__(self, code: int, state: str, summary: str) -> None:
        super().__init__(code)
        self.state = state
        self.summary = summary


@dataclass(frozen=True, slots=True)
class BrowserRunResult:
    code: int
    state: str
    summary: str

    def report(self, write_error: Callable[[str], None]) -> str:
        if self.state == "green":
            return "E2E passed."
        label = "failed" if self.state == "red" else self.state
        detail = f": {self.summary}" if self.summary else ""
        write_error(f"E2E {label} (exit {self.code}){detail}.")
        raise BrowserRunExit(self.code, self.state, self.summary)


@dataclass(frozen=True, slots=True)
class _PlaywrightReport:
    counts: dict[str, int]
    failures: list[list[str]]
    stopped: bool

    @classmethod
    def parse(cls, raw: object) -> "_PlaywrightReport | None":
        if not isinstance(raw, dict):
            return None
        counts = raw.get("counts", raw)
        failures = raw.get("failures", [])
        stopped = raw.get("stopped", False)
        if not isinstance(counts, dict) or not all(type(n) is int and n >= 0 for n in counts.values()):
            return None
        if not isinstance(failures, list) or not all(
            isinstance(group, list) and all(isinstance(error, str) for error in group) for group in failures
        ):
            return None
        return cls(counts, failures, stopped) if isinstance(stopped, bool) else None


def _environment_fault(failures: Sequence[Sequence[str]], failed: int) -> str:
    if not failed or len(failures) != failed or not all(failures):
        return ""
    causes = dict.fromkeys(browser_environment_fault(error) for group in failures for error in group)
    return "; ".join(causes) if "" not in causes else ""


def _classify(
    code: int, counts: dict[str, int], failures: Sequence[Sequence[str]], *, stopped: bool
) -> BrowserRunResult:
    summary = ", ".join(f"{n} {label}" for label, n in counts.items() if n)
    passed = counts.get("passed", 0) + counts.get("flaky", 0)
    failed = sum(counts.get(key, 0) for key in ("failed", "error", "errors"))
    fault = _environment_fault(failures, failed)
    skipped_on_failure = counts.get("skipped") and not fault and (not passed or code or failed)
    blocked = counts.get("blocked by dependencies") and not fault
    if counts.get("did not run") or counts.get("interrupted") or skipped_on_failure or stopped or blocked:
        return BrowserRunResult(code or 1, "partial", summary)
    if fault:
        return BrowserRunResult(code or 1, ENVIRONMENT_CAUSE, fault)
    if code or failed:
        return BrowserRunResult(code or 1, "red", summary)
    if not passed:
        return BrowserRunResult(1, "unverified", summary or "no executed test result")
    return BrowserRunResult(0, "green", summary)


@dataclass(slots=True)
class _PytestTotals:
    selected: int | None = None
    counts: dict[str, int] = field(default_factory=dict)
    stopped: bool = False

    def observe(self, line: str) -> None:
        text = _ANSI.sub("", line).strip().strip("=").strip()
        if start := _PYTEST_START.match(text) or _XDIST_START.fullmatch(text):
            selected = re.search(r"/ (\d+) selected\b", text)
            self.selected = int((selected or start)[1])
        elif text.strip("! ").startswith("stopping after "):
            self.stopped = True
        elif _PYTEST_END.fullmatch(text):
            self.counts = {label: int(count) for count, label in _COUNT.findall(text)}

    def result(self, code: int, failures: list[list[str]]) -> BrowserRunResult:
        counts = self.counts.copy()
        remaining = max(0, (self.selected or 0) - sum(counts.values()))
        if remaining and counts:
            counts["did not run"] = counts.get("did not run", 0) + remaining
        return _classify(code, counts, failures, stopped=self.stopped and self.selected is None)


def _last_line(output: str) -> str:
    return next((line for raw in reversed(output.splitlines()) if (line := _ANSI.sub("", raw).strip())), "")


def _pytest_failures(report: Path) -> list[list[str]]:
    return [[message] for case in read_junit_cases(report) for message in (*case.failures, *case.errors)]


def run_pytest_suite(
    command: Sequence[str], *, cwd: Path, env: dict[str, str] | None, report: Path | None
) -> BrowserRunResult:
    """*report* is the junit file this host can read the failures from; ``None`` reads them from nowhere."""
    totals = _PytestTotals()
    code = run_streamed(command, cwd=cwd, env=env, check=False, observe_stdout=totals.observe)
    return totals.result(code, _pytest_failures(report) if code == 1 and report is not None else [])


def run_playwright_suite(
    command: Sequence[str], *, cwd: Path, env: dict[str, str] | None = None, expected_spec: Path | None = None
) -> BrowserRunResult:
    """Keep the checkout's configured reporters and collect test outcomes from the same Playwright run."""
    variables = dict(environ() if env is None else env)
    with TemporaryDirectory(prefix="t3-browser-counts-") as directory:
        report = Path(directory) / "counts.json"
        variables["T3_PLAYWRIGHT_COUNTS_FILE"] = str(report)
        if expected_spec is not None:
            variables["T3_PLAYWRIGHT_EXPECTED_SPEC"] = str(expected_spec)
        add_counts_reporter(variables)
        try:
            code, diagnostic = run_streamed(command, cwd=cwd, env=variables), ""
        except CommandFailedError as error:
            code, diagnostic = error.returncode, _last_line(error.stderr)
        return _playwright_result(report, code, diagnostic, require_spec=expected_spec is not None)


def _playwright_result(report: Path, code: int, diagnostic: str, *, require_spec: bool) -> BrowserRunResult:
    try:
        outcome = _PlaywrightReport.parse(json.loads(report.read_bytes()))
    except (ValueError, OSError) as exc:
        if require_spec and isinstance(exc, FileNotFoundError):
            unread = "Playwright did not report a registered spec outcome"
        else:
            unread = "the browser counts could not be read"
        return BrowserRunResult(
            code or 1, "unverified", f"{unread}; the runner said: {diagnostic}" if diagnostic else unread
        )
    if outcome is None:
        return BrowserRunResult(code or 1, "unverified", "the browser counts are invalid")
    spec_passed = outcome.counts.pop("spec_passed", 0)
    spec_failed = outcome.counts.pop("spec_failed", 0)
    result = _classify(code, outcome.counts, outcome.failures, stopped=outcome.stopped)
    if require_spec and result.state == "green" and not spec_passed:
        return BrowserRunResult(1, "unverified", "Playwright reported no passing tests from the registered spec")
    if require_spec and result.state == "red" and not spec_failed:
        return BrowserRunResult(
            result.code, "unverified", "Playwright reported no failed tests from the registered spec"
        )
    return result
