"""Shared test-infra helper: pin the agent-harness signature this process carries.

A suite run from inside a headless agent inherits that agent's signature, so a test
about "an answer from a terminal" must clear it rather than assume a clean env.
"""

from collections.abc import Collection, Generator, Mapping
from contextlib import contextmanager

from teatree.utils.env import patched_environ

HEADLESS_AGENT_ENV: Mapping[str, str] = {"CLAUDE_AGENT_SDK_VERSION": "0.2.161", "CLAUDE_CODE_ENTRYPOINT": "sdk-py"}
HUMAN_CLI_ENV: Mapping[str, str] = {
    "CLAUDECODE": "1",
    "CLAUDE_CODE_ENTRYPOINT": "cli",
    "CLAUDE_CODE_SESSION_ID": "sess-abc",
}
_AGENT_ONLY_ENV = (
    "CLAUDE_AGENT_SDK_VERSION",
    "T3_DISPATCHED_AGENT",
    "T3_LOOP_RUNNER_SESSION",
    "T3_LOOP_RUNNER_PID",
    "T3_LOOP_SESSION_ID",
)


@contextmanager
def harness_signature(env: Mapping[str, str]) -> Generator[None]:
    """Carry exactly *env*'s harness signature for the block; an empty *env* is a plain terminal."""
    with patched_environ(env, remove=tuple(name for name in HEADLESS_AGENT_ENV if name not in env)):
        yield


@contextmanager
def human_cli_session(extra: Mapping[str, str] | None = None, *, drop: Collection[str] = ()) -> Generator[None]:
    """A human-driven CLI session carrying its identity; *extra* is layered on and *drop* names are removed."""
    env = {name: value for name, value in (HUMAN_CLI_ENV | (extra or {})).items() if name not in drop}
    with patched_environ(env, remove=tuple(name for name in (*HUMAN_CLI_ENV, *_AGENT_ONLY_ENV) if name not in env)):
        yield
