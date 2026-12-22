"""Whether this process is a person's Claude Code CLI session, read from the transport's own env contract."""

import os

CLI_MARKER_ENV = "CLAUDECODE"
ENTRYPOINT_ENV = "CLAUDE_CODE_ENTRYPOINT"
SDK_VERSION_ENV = "CLAUDE_AGENT_SDK_VERSION"
#: Set by the Claude Code CLI and the Agent SDK in every process they start.
HARNESS_ENV_NAMES = (CLI_MARKER_ENV, ENTRYPOINT_ENV, SDK_VERSION_ENV)


def _env(name: str) -> str:
    return os.environ.get(name, "").strip()


def is_human_driven_cli() -> bool:
    """Mirrors ``hooks/scripts/session_lane.py``, which ships in no distribution; a parity test binds the two."""
    return bool(_env(CLI_MARKER_ENV)) and _env(ENTRYPOINT_ENV).lower() == "cli" and not _env(SDK_VERSION_ENV)
