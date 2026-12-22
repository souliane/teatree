"""The src-side reading of the Claude session lane must agree with the hook-side one."""

import pytest

from hooks.scripts.session_lane import LANE_INTERACTIVE_CLI, session_lane
from teatree.agents.claude_lane import HARNESS_ENV_NAMES, is_human_driven_cli
from teatree.utils.env import patched_environ

_ENVS = [
    {"CLAUDECODE": "1"},
    {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli"},
    {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": " CLI "},
    {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "cli", "CLAUDE_AGENT_SDK_VERSION": "0.2.161"},
    {"CLAUDECODE": "1", "CLAUDE_CODE_ENTRYPOINT": "sdk-py"},
    {"CLAUDE_CODE_ENTRYPOINT": "cli"},
    {"CLAUDECODE": "  ", "CLAUDE_CODE_ENTRYPOINT": "cli"},
]


@pytest.mark.parametrize("env", _ENVS)
def test_the_src_reading_agrees_with_the_hook_lane(env: dict[str, str]) -> None:
    with patched_environ(env, remove=tuple(name for name in HARNESS_ENV_NAMES if name not in env)):
        assert is_human_driven_cli() is (session_lane() == LANE_INTERACTIVE_CLI)
