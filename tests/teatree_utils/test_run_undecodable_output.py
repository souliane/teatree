"""Output a command wrote in no encoding at all reaches the caller; it never crashes the call.

A reclaim round died decoding a 32 MB listing at a raw 0xe0 byte, and the loop that drove it read the dead
round as "nothing more to free". Every text-mode helper in ``teatree.utils.run`` decodes with replacement.
"""

import ast
import sys
from collections.abc import Callable
from functools import partial
from pathlib import Path
from subprocess import CompletedProcess

import pytest

from teatree.utils import run
from teatree.utils.run import (
    DEVNULL,
    PIPE,
    CommandFailedError,
    run_allowed_to_fail,
    run_bounded_group,
    run_checked,
    run_streamed,
    spawn,
    spawn_session_leader,
)

_RAW_BYTES = "import sys; sys.stdout.buffer.write(b'before \\xe0 after\\n'); sys.stderr.buffer.write(b'err \\xe0\\n')"
_RAW_BYTES_AND_FAIL = f"{_RAW_BYTES}; sys.exit(3)"


def _command(script: str) -> list[str]:
    return [sys.executable, "-c", script]


@pytest.mark.parametrize("helper", [run_checked, run_allowed_to_fail, partial(run_bounded_group, timeout=30)])
def test_a_captured_run_returns_the_output_with_the_raw_byte_replaced(
    helper: Callable[[list[str]], CompletedProcess[str]],
) -> None:
    result = helper(_command(_RAW_BYTES))

    assert result.stdout == "before � after\n"
    assert result.stderr == "err �\n"


def test_a_spawned_child_reads_back_with_the_raw_byte_replaced() -> None:
    output, _ = spawn(_command(_RAW_BYTES), stdout=PIPE, stderr=DEVNULL).communicate()

    assert output == "before \ufffd after\n"


def test_a_session_leader_reads_back_with_the_raw_byte_replaced() -> None:
    output, _ = spawn_session_leader(_command(_RAW_BYTES), stdio=(DEVNULL, PIPE, DEVNULL)).communicate()

    assert output == "before \ufffd after\n"


def test_a_streamed_run_forwards_the_raw_byte_replaced(capsys: pytest.CaptureFixture[str]) -> None:
    assert run_streamed(_command(_RAW_BYTES_AND_FAIL), check=False) == 3

    assert "err �" in capsys.readouterr().err


def test_a_failed_streamed_run_carries_the_replaced_stderr() -> None:
    with pytest.raises(CommandFailedError) as failure:
        run_streamed(_command(_RAW_BYTES_AND_FAIL))

    assert "err �" in failure.value.stderr


def test_every_text_mode_subprocess_in_the_helper_replaces_undecodable_bytes() -> None:
    tree = ast.parse(Path(run.__file__).read_text(encoding="utf-8"))
    text_mode = [call for call in ast.walk(tree) if isinstance(call, ast.Call) and _keyword(call, "text") is True]
    unguarded = [call.lineno for call in text_mode if _keyword(call, "errors") != "replace"]

    assert text_mode, "the pin found no text-mode subprocess call, so it would pass whatever the helper does"
    assert unguarded == [], f"text-mode subprocess calls without errors='replace' at run.py lines {unguarded}"


def _keyword(call: ast.Call, name: str) -> object:
    for keyword in call.keywords:
        if keyword.arg == name and isinstance(keyword.value, ast.Constant):
            return keyword.value.value
    return None
