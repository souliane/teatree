# test-path: cross-cutting
# Drives hooks/scripts/interactive_prompt_opt_in.py as the harness runs it; no src/teatree mirror.
"""A typed ``/t3:interactive`` opts the session in.

Claude Code expands a typed plugin command inline: no ``Skill`` tool call and no ``InstructionsLoaded`` event
names the skill, so the two existing opt-in paths never see it. The ``UserPromptSubmit`` script writes the
opt-in marker for a prompt that STARTS with the command, and does nothing else.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = _ROOT / "hooks" / "scripts" / "interactive_prompt_opt_in.py"


def _submit(prompt: str, state: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(_SCRIPT)],
        input=json.dumps({"session_id": "typed", "hook_event_name": "UserPromptSubmit", "prompt": prompt}),
        capture_output=True,
        text=True,
        env={
            "PATH": "/usr/bin:/bin",
            "T3_HOOK_STATE_DIR": str(state),
            "CLAUDECODE": "1",
            "CLAUDE_CODE_ENTRYPOINT": "cli",
        },
        timeout=60,
        check=False,
    )


_EXPANDED = "<command-message>t3:interactive</command-message>\n<command-name>/t3:interactive</command-name>\n"


@pytest.mark.parametrize(
    "prompt", ["/t3:interactive", "/interactive", "  /t3:interactive watch the factory", _EXPANDED]
)
def test_a_typed_interactive_command_opts_the_session_in(prompt: str, tmp_path: Path) -> None:
    state = tmp_path / "state"
    result = _submit(prompt, state)

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert (state / "typed.teatree-active").is_file()


@pytest.mark.parametrize(
    "prompt",
    [
        "fix the bug",
        "/t3:code",
        "please run /t3:interactive",
        "/interactively",
        "/t3:interactive-ish",
        "",
        f"see this: {_EXPANDED}",
        "<command-message>t3:code</command-message>\n<command-name>/t3:code</command-name>",
    ],
)
def test_any_other_prompt_leaves_the_session_untouched(prompt: str, tmp_path: Path) -> None:
    state = tmp_path / "state"
    result = _submit(prompt, state)

    assert (result.returncode, result.stdout, result.stderr) == (0, "", "")
    assert not state.exists()
