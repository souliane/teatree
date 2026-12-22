"""A bare `which`, `type` or `whereis` of listed tool names is not read as running them.

Only that segment is exempt; every other segment of the call, and any other lookup, is decided as before.
"""

import pytest

from teatree.session_guard.command_inventory import ActionKind
from teatree.session_guard.session_actions import Ownership, gated_action

_OWN = "556-own-branch"
_OWNERSHIP = Ownership(branches={_OWN}, current_branch=lambda _cwd: _OWN, cwd="/wt")


def _action(command: str) -> ActionKind | None:
    action = gated_action("Bash", {"command": command}, _OWNERSHIP)
    return action.kind if action is not None else None


@pytest.mark.parametrize(
    "command",
    [
        # Two lookups exactly as the runs wrote them, beside commands that are no action either.
        (
            "cat deploy/gcp/priv-bin/git; echo ---; which docker glab git prek shellcheck shfmt bats 2>&1;"
            " docker ps 2>&1 | head -2"
        ),
        'grep -n "repo:\\|rev:" .pre-commit-config.yaml | head -40; which docker glab git jq shellcheck shfmt 2>&1 | head',
        "which jq",
        "which git",
        "which glab git docker >/dev/null",
        "type -a git glab",
        "whereis git gh",
    ],
)
def test_a_lookup_of_listed_tool_names_is_no_action(command: str) -> None:
    assert _action(command) is None


@pytest.mark.parametrize(
    "command",
    [
        "which git push origin main",
        "which glab mr merge 5",
        "type git push origin main",
        "whereis git push origin main",
        'which() { git "$@"; }; which push origin main',
        "PATH=/x:$PATH which git push origin main",
        "hash -p /usr/bin/git which; which push origin HEAD:main",
        "eval which git push origin main",
        "source ./x; which git push origin main",
        "./which git push origin HEAD:other-branch",
        "/tmp/x/which git push origin HEAD:other-branch",
    ],
)
def test_a_lookup_that_names_anything_else_is_decided_as_before(command: str) -> None:
    assert _action(command) is not None


def test_a_push_beside_an_exempt_lookup_is_decided_as_before() -> None:
    assert _action("which docker git; git push origin HEAD:main") is ActionKind.MERGE
