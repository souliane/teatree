"""A run whose ``claude`` child dies is recorded with the child's own error output, not the SDK's fixed placeholder."""

import json
import logging
import traceback
from collections.abc import Mapping, Sequence
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import ClassVar

import pytest
from claude_agent_sdk import ProcessError
from django.test import TransactionTestCase

from teatree.agents.cli_crash_report import exit_in_words
from teatree.core.modelkit.task_failure_taxonomy import FailureKind, classify_failure
from teatree.core.models import Task, TaskAttempt
from teatree.core.tasks import execute_task
from teatree.utils.run import redact_secrets
from tests._fake_claude_cli_kit import harness_spawning, installed_fake_claude_cli
from tests._routed_dispatch_kit import PHASE, admit_dispatch_loop, install_skill_root, new_planned_task, use_config_db

PLACEHOLDER = "Check stderr output for details"
FAKE_TOKEN = "ghp_" + "x" * 36

_CLI_BODY = r"""
import json
import os
import signal
import sys


def emit(message):
    sys.stdout.write(json.dumps(message) + "\n")
    sys.stdout.flush()


def write_stderr_then_die():
    for line in SCRIPT["stderr_lines"]:
        sys.stderr.write(line + "\n")
    sys.stderr.flush()
    if "signal" in SCRIPT["die"]:
        os.kill(os.getpid(), getattr(signal, SCRIPT["die"]["signal"]))
    if "exit_code" in SCRIPT["die"]:
        sys.exit(SCRIPT["die"]["exit_code"])


for raw in sys.stdin:
    message = json.loads(raw)
    if message["type"] == "control_request":
        if SCRIPT["dies_during"] == "handshake":
            write_stderr_then_die()
        reply = {"subtype": "success", "request_id": message["request_id"], "response": {}}
        emit({"type": "control_response", "response": reply})
    elif message["type"] == "user":
        write_stderr_then_die()
        block = {"type": "text", "text": SCRIPT["reply"]}
        emit({"type": "assistant", "session_id": "s", "message": {"role": "assistant", "model": "m", "content": [block]}})
        emit({"type": "result", "subtype": "success", "duration_ms": 1, "duration_api_ms": 1, "is_error": False,
              "num_turns": 1, "session_id": "s", "total_cost_usd": 0.0, "usage": {}, "result": SCRIPT["reply"]})
"""


def cli_source(
    *, stderr_lines: Sequence[str] = (), die: Mapping[str, str | int] | None = None, dies_during: str = "turn"
) -> str:
    script = {
        "stderr_lines": list(stderr_lines),
        "die": dict(die or {}),
        "dies_during": dies_during,
        "reply": json.dumps({"summary": "Done"}),
    }
    return f"SCRIPT = {script!r}\n{_CLI_BODY}"


# TransactionTestCase: execute_task samples usage on a worker thread that a TestCase transaction locks out
class TestACrashedCliIsRecordedWithItsErrorOutput(TransactionTestCase):
    databases: ClassVar[set[str]] = {"default"}

    def setUp(self) -> None:
        use_config_db(self, {})
        install_skill_root(self)
        admit_dispatch_loop()
        self.task = new_planned_task()

    def dispatch(self, **script: Sequence[str] | Mapping[str, str | int]) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        cli = self.enterContext(installed_fake_claude_cli(directory, cli_source(**script)))
        self.enterContext(harness_spawning(cli))
        execute_task.func(self.task.pk, PHASE)

    def crashed_task(self, **script: Sequence[str] | Mapping[str, str | int]) -> Task:
        with pytest.raises(ProcessError):
            self.dispatch(**script)
        return Task.objects.get(pk=self.task.pk)

    def test_a_sigterm_death_records_the_signal_and_what_the_process_wrote_and_reads_as_interrupted(self) -> None:
        task = self.crashed_task(stderr_lines=["worker restarting"], die={"signal": "SIGTERM"})

        assert "killed by SIGTERM" in task.failure_reason
        assert task.failure_reason.count("worker restarting") == 1
        assert PLACEHOLDER not in task.failure_reason
        assert task.failure_kind == FailureKind.INTERRUPTED

    def test_a_silent_nonzero_exit_says_so_and_records_the_exit_code(self) -> None:
        task = self.crashed_task(die={"exit_code": 3})

        assert "the process wrote no error output" in task.failure_reason
        assert "Command failed (exit code: 3)" in task.failure_reason
        assert PLACEHOLDER not in task.failure_reason
        assert task.failure_kind == FailureKind.HARNESS_CRASH

    def test_the_recorded_output_is_a_bounded_tail_with_a_token_shaped_string_masked(self) -> None:
        lines = [f"line-{n:02d}" for n in range(30)]
        task = self.crashed_task(
            stderr_lines=[*lines, f"auth failed for {FAKE_TOKEN}", "y" * 5_000, "last line"], die={"exit_code": 1}
        )

        assert "line-13" in task.failure_reason
        assert "line-12" not in task.failure_reason
        assert "y" * 400 in task.failure_reason
        assert "y" * 401 not in task.failure_reason
        assert FAKE_TOKEN not in task.failure_reason
        assert "auth failed for <redacted>" in task.failure_reason

    def test_a_tail_quoting_another_kinds_phrase_is_still_a_harness_crash(self) -> None:
        task = self.crashed_task(stderr_lines=["unknown overlay x"], die={"exit_code": 1})

        assert "unknown overlay x" in task.failure_reason
        assert task.failure_kind == FailureKind.HARNESS_CRASH

    def test_a_cli_that_dies_before_the_handshake_is_recorded_with_its_error_output(self) -> None:
        task = self.crashed_task(
            stderr_lines=["error: unknown option '--bad'"], die={"exit_code": 2}, dies_during="handshake"
        )

        assert "error: unknown option '--bad'" in task.failure_reason
        assert "Command failed (exit code: 2)" in task.failure_reason
        assert PLACEHOLDER not in task.failure_reason
        assert task.failure_kind == FailureKind.HARNESS_CRASH

    def test_a_clean_run_records_no_stderr_text_and_leaves_it_in_the_worker_log_below_warning(self) -> None:
        with self.assertLogs("teatree.agents.cli_crash_report", level=logging.INFO) as logged:
            self.dispatch(stderr_lines=["benign warning"])

        attempt = TaskAttempt.objects.get(task=self.task)
        assert attempt.exit_code == 0
        assert "benign warning" not in f"{attempt.error}{attempt.result}"
        assert "benign warning" in "\n".join(logged.output)
        assert all(record.levelno < logging.WARNING for record in logged.records)


@pytest.mark.parametrize(("exit_code", "words"), [(-35, "killed by signal 35"), (None, "Command failed")])
def test_an_exit_without_a_named_signal_is_still_put_in_words(exit_code: int | None, words: str) -> None:
    assert words in exit_in_words(exit_code)


def traceback_of(error: Exception) -> str:
    try:
        raise error
    except type(error):
        return traceback.format_exc()


@pytest.mark.parametrize(
    ("exit_code", "kind"),
    [
        (-15, FailureKind.INTERRUPTED),
        (-35, FailureKind.HARNESS_CRASH),
        (3, FailureKind.HARNESS_CRASH),
        (None, FailureKind.HARNESS_CRASH),
    ],
)
def test_every_exit_the_report_names_keeps_its_kind_whatever_the_tail_quotes(exit_code: int | None, kind: str) -> None:
    report = ProcessError(exit_in_words(exit_code), exit_code=exit_code, stderr="unknown overlay x")

    assert classify_failure(traceback_of(report)) == kind


@pytest.mark.parametrize(
    "not_the_report",
    [
        ProcessError("Command failed with exit code 1", exit_code=1, stderr="unknown overlay x"),
        RuntimeError("unknown overlay x\nclaude_agent_sdk._errors.ProcessError: Command failed (exit code: 1)"),
    ],
    ids=["the SDK's raw exit error", "a report line quoted below another exception"],
)
def test_a_traceback_that_is_not_the_report_keeps_the_kind_its_text_names(not_the_report: Exception) -> None:
    assert classify_failure(traceback_of(not_the_report)) == FailureKind.OVERLAY_UNKNOWN


@pytest.mark.parametrize(
    "token",
    [
        "github_pat_" + "x" * 30,
        "glpat-" + "x" * 20,
        "xoxb-" + "1" * 12,
        "sk-ant-api03-" + "x" * 24,
        "sk-" + "x" * 24,
    ],
)
def test_a_token_standing_alone_in_text_is_masked(token: str) -> None:
    assert redact_secrets(f"auth failed for {token} twice") == "auth failed for <redacted> twice"


def test_an_ordinary_hyphenated_word_is_left_alone() -> None:
    word = "task-" + "a" * 20

    assert redact_secrets(word) == word
