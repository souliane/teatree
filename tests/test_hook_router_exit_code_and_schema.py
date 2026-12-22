# test-path: cross-cutting — the hook router reads the config store in the control database (teatree.config).
"""hook_router.main() must exit 2 on deny + emit nested schema.

Claude Code 2.1.146 silently ignored exit-0 deny payloads from
``PreToolUse`` hooks. The harness now honours **exit code 2** only.
The router's ``main()`` must therefore exit 2 whenever any handler
emits a deny, and 0 otherwise.

Independently, the modern Claude Code SDK schema
(``claude_agent_sdk.types.PreToolUseHookSpecificOutput``) expects the
``permissionDecision`` field nested inside ``hookSpecificOutput``:

    {"hookSpecificOutput": {
        "hookEventName": "PreToolUse",
        "permissionDecision": "deny",
        "permissionDecisionReason": "..."}}

Every deny emit site must produce that nested shape (legacy flat
fields may co-exist for backward-compat with existing consumers, but
the nested form must be present).

These tests are integration-style: ``main()`` is invoked as a
subprocess so the real exit code propagates through ``sys.exit``.
"""

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

from teatree.config.control_database import URL_SETTING

HOOK_ROUTER = Path(__file__).resolve().parent.parent / "hooks" / "scripts" / "hook_router.py"


def _run_router(event: str, payload: dict) -> subprocess.CompletedProcess[str]:
    """Run hook_router.py as a subprocess; return (returncode, stdout, stderr).

    Runs with ``HOME`` at a clean temp dir and no the control database URL /
    ``XDG_DATA_HOME`` so the gates' DB-home config reads resolve to an absent store
    and see their defaults, isolating these deny/allow assertions from the developer's
    real config.
    """
    with tempfile.TemporaryDirectory() as home:
        env: dict[str, str] = {**os.environ, "HOME": home, "USERPROFILE": home}
        env.pop("XDG_DATA_HOME", None)
        env.pop(URL_SETTING, None)
        return subprocess.run(
            [sys.executable, str(HOOK_ROUTER), "--event", event],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            check=False,
            timeout=30,
            env=env,
        )


# A heavy main-agent Bash is never refused: it only nudges the agent to yield.
def _main_agent_heavy_bash() -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": "uv run pytest --no-cov -q"}}


# ``git add -A`` is refused by a check that is always on, so it is the deny this contract exercises.
def _main_agent_git_add_all() -> dict:
    return {"tool_name": "Bash", "tool_input": {"command": "git add -A"}}


def _subagent_heavy_bash() -> dict:
    return {
        "tool_name": "Bash",
        "tool_input": {"command": "uv run pytest --no-cov -q"},
        "agent_id": "a4ad83956ff699aaa",
        "agent_type": "general-purpose",
    }


# ── Test 1: deny ⇒ exit code 2 ────────────────────────────────────────


class TestDenyExitsCodeTwo:
    """Deny verdicts must propagate as ``sys.exit(2)`` from ``main()``.

    The git-add-all check denies ``git add -A``. The router's ``main()`` MUST exit 2
    so Claude Code 2.1.146+ honours the deny — an exit-0 deny is silently ignored by
    the harness.
    """

    def test_git_add_all_denied_exits_2(self) -> None:
        result = _run_router("PreToolUse", _main_agent_git_add_all())
        assert result.returncode == 2, f"deny must exit 2 (got {result.returncode}); stdout={result.stdout!r}"
        out = json.loads(result.stdout)
        assert out["hookSpecificOutput"]["permissionDecision"] == "deny"


# ── Test 2: allow / no-op ⇒ exit code 0 ───────────────────────────────


class TestAllowOrNoopExitsCodeZero:
    """Payloads no handler denies must keep exit 0 (the fail-open path).

    The orchestrator-boundary handler does NOT deny sub-agent Bash,
    main-agent quick Bash, or main-agent orchestration verbs. A
    registered allow handler or no handler firing must leave the router
    exiting 0.
    """

    def test_main_agent_heavy_bash_is_never_refused_exits_0(self) -> None:
        result = _run_router("PreToolUse", _main_agent_heavy_bash())
        assert result.returncode == 0, (
            f"a main-agent heavy Bash must not be refused (got rc={result.returncode}); stdout={result.stdout!r}"
        )
        assert "deny" not in result.stdout

    def test_subagent_heavy_bash_not_denied_exits_0(self) -> None:
        result = _run_router("PreToolUse", _subagent_heavy_bash())
        assert result.returncode == 0, (
            f"sub-agent heavy Bash must not be denied (got rc={result.returncode}); stdout={result.stdout!r}"
        )

    def test_main_agent_quick_bash_not_denied_exits_0(self) -> None:
        payload = {"tool_name": "Bash", "tool_input": {"command": "git status"}}
        result = _run_router("PreToolUse", payload)
        assert result.returncode == 0, (
            f"main-agent quick Bash must not be denied (got rc={result.returncode}); stdout={result.stdout!r}"
        )

    def test_main_agent_ask_user_question_not_denied_exits_0(self) -> None:
        # AskUserQuestion is a sanctioned orchestration verb and is exempt
        # from both the orchestrator-execution-boundary gate (it's an
        # orchestration action) and the agent-plan-gate (which only
        # targets Agent/Task). No registered PreToolUse handler should
        # deny it for the main agent.
        payload = {"tool_name": "AskUserQuestion", "tool_input": {"questions": []}}
        result = _run_router("PreToolUse", payload)
        assert result.returncode == 0, (
            f"AskUserQuestion must not be denied (got rc={result.returncode}); stdout={result.stdout!r}"
        )

    def test_unknown_event_exits_0(self) -> None:
        # No handlers registered for an unknown event ⇒ silent passthrough.
        result = _run_router("UnknownEvent", {})
        assert result.returncode == 0


# ── Test 3: nested hookSpecificOutput schema for deny ─────────────────


class TestDenyJsonUsesNestedHookSpecificOutputSchema:
    """Every deny site must emit ``hookSpecificOutput.permissionDecision``.

    The modern Claude Code SDK schema (PreToolUseHookSpecificOutput)
    places ``permissionDecision`` inside ``hookSpecificOutput``. The
    legacy flat shape (``{"permissionDecision": "deny", ...}``) works
    today but is at risk of silent regression. The router emits the
    nested shape uniformly via a shared helper so every deny site is
    immune to that drift.
    """

    def test_deny_is_nested(self) -> None:
        result = _run_router("PreToolUse", _main_agent_git_add_all())
        out = json.loads(result.stdout)

        nested = out.get("hookSpecificOutput")
        assert nested is not None, "deny must include hookSpecificOutput envelope"
        assert nested.get("hookEventName") == "PreToolUse"
        assert nested.get("permissionDecision") == "deny"
        assert isinstance(nested.get("permissionDecisionReason"), str)
        assert nested["permissionDecisionReason"], "reason must be non-empty"
