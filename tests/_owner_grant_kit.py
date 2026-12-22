"""Drive the vendored PreToolUse hooks against the real grant store: only the `t3` subprocess boundary is replaced."""

import time
from importlib import import_module
from pathlib import Path
from types import ModuleType, SimpleNamespace

import pytest
from typer.testing import CliRunner

from teatree.cli.tools import tool_app
from teatree.core.modelkit.card_subject import CardSubject
from teatree.core.modelkit.owner_decision import AdminDecision
from teatree.core.modelkit.question_card import CardOption, QuestionCard
from teatree.core.models import OwnerGrant
from teatree.core.models.owner_grant import ALL_GATES, GrantScope, GrantWitness

REPO_ROOT = Path(__file__).resolve().parents[1]
SESSION = "grant-session"
SLACK_CHANNEL = "D0OWNER"
SLACK_TS = "1730926000.000100"
SLACK_SOURCE = f"slack:{SLACK_CHANNEL}:{SLACK_TS}"
CARD = QuestionCard(
    about=CardSubject.factory("The widget rollout plan"),
    decision=AdminDecision.ARCHITECTURE,
    checked=("No standing answer covers it.",),
    blocker="Only the owner can choose.",
    why="The answer changes what the factory does next.",
    options=(CardOption("Yes", "I go ahead.", recommended=True), CardOption("No", "I leave it as it is.")),
)


def hook_module(monkeypatch: pytest.MonkeyPatch, name: str) -> ModuleType:
    monkeypatch.syspath_prepend(str(REPO_ROOT))
    module = import_module(f"hooks.scripts.{name}")
    # The hook ceiling's clock starts at the first import in the process; a long-lived test worker has spent it by
    # now, and every in-hook git probe would answer "no time left". Each test gets a fresh one.
    monkeypatch.setattr(import_module("hooks.scripts.hook_budget"), "_STARTED_AT", time.monotonic())
    return module


def install_in_process_t3(monkeypatch: pytest.MonkeyPatch) -> None:
    """The hook calls `t3 tool ...` as a subprocess; here the same typer app answers in this process."""
    escape_module = hook_module(monkeypatch, "gate_escape")

    def run_t3(argv: list[str], *, stdin_text: str | None = None, **_kwargs: object) -> SimpleNamespace:
        result = CliRunner().invoke(tool_app, argv[2:], input=stdin_text)
        return SimpleNamespace(returncode=result.exit_code, stdout=result.stdout, stderr="")

    monkeypatch.setattr(escape_module, "t3_argv", lambda *args: ["t3", *args])
    monkeypatch.setattr(escape_module, "run_t3", run_t3)


def hook_call(tmp_path: Path, command: str, *, call_id: str = "call-1") -> dict[str, object]:
    return {
        "session_id": SESSION,
        "cwd": str(tmp_path),
        "tool_name": "Bash",
        "tool_input": {"command": command},
        "tool_use_id": call_id,
        "hook_event_name": "PreToolUse",
    }


def pre_tool_use(monkeypatch: pytest.MonkeyPatch, data: dict[str, object]) -> None:
    hook_context = hook_module(monkeypatch, "hook_context")
    monkeypatch.setattr(hook_context, "CURRENT_EVENT", "PreToolUse")
    monkeypatch.setattr(hook_context, "CURRENT_DATA", data)


def widest_grant(*, found: bool = True) -> OwnerGrant:
    return OwnerGrant.objects.record(
        quote="yes, go ahead with all of it",
        source=SLACK_SOURCE,
        recorded_by="slack-listener:U0OWNER",
        scope=GrantScope(gates=(ALL_GATES,), subject=""),
        witness=GrantWitness(quote_found=found),
    )
