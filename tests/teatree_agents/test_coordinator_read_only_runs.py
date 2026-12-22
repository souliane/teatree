"""A coordinator run answering someone who is not an admin is limited to read tools, by the same hook as every run."""

import asyncio
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import pytest
from django.test import TestCase

from teatree.agents._runner_options import _build_options
from teatree.agents.claude_coordinator_limits import CoordinatorLimits
from teatree.core.modelkit.phase_tools import OWN_MESSAGE_WRITES
from teatree.core.models import Session, Task, Ticket
from teatree.core.models.asker import asker_is_admin

if TYPE_CHECKING:
    from claude_agent_sdk.types import PreToolUseHookInput


def _decide(limits: CoordinatorLimits, tool_name: str, tool_input: object) -> dict[str, Any]:
    payload = {"tool_name": tool_name, "tool_input": tool_input}
    return cast(
        "dict[str, Any]",
        asyncio.run(limits.pre_tool_use(cast("PreToolUseHookInput", payload), None, {"signal": None})),
    )


def _denied(verdict: dict[str, Any]) -> bool:
    return verdict.get("hookSpecificOutput", {}).get("permissionDecision") == "deny"


class TestColleagueRunIsLimitedToReadTools:
    @pytest.mark.parametrize(
        ("tool", "tool_input"),
        [
            ("Read", {"file_path": "/tmp/notes.txt"}),
            ("Glob", {"pattern": "*.py", "path": "/tmp"}),
            ("Bash", {"command": "ls /tmp"}),
            ("Bash", {"command": "git status"}),
        ],
    )
    def test_colleague_run_keeps_the_read_tools_and_the_read_only_shell(self, tool: str, tool_input: dict) -> None:
        assert not _denied(_decide(CoordinatorLimits(read_only=True), tool, tool_input))

    def test_colleague_run_keeps_a_recursive_search_of_a_scratch_folder(self, tmp_path: Path) -> None:
        scratch = tmp_path / "scratch"
        scratch.mkdir()

        assert not _denied(_decide(CoordinatorLimits(read_only=True), "Grep", {"pattern": "x", "path": str(scratch)}))

    @pytest.mark.parametrize(
        ("tool", "tool_input"),
        [
            ("Write", {"file_path": "/tmp/notes.txt", "content": "x"}),
            ("Edit", {"file_path": "/tmp/notes.txt", "old_string": "a", "new_string": "b"}),
            ("MultiEdit", {"file_path": "/tmp/notes.txt", "edits": []}),
            ("NotebookEdit", {"notebook_path": "/tmp/n.ipynb", "new_source": "x"}),
        ],
    )
    def test_colleague_run_is_refused_a_write(self, tool: str, tool_input: dict) -> None:
        assert _denied(_decide(CoordinatorLimits(read_only=True), tool, tool_input))

    @pytest.mark.parametrize("command", ["gh pr merge 5", "git merge main", "glab mr merge 5"])
    def test_colleague_run_is_refused_a_merge(self, command: str) -> None:
        assert _denied(_decide(CoordinatorLimits(read_only=True), "Bash", {"command": command}))

    @pytest.mark.parametrize(
        "command",
        [
            "t3 teatree live pause 5",
            "t3 teatree live list",
            "t3 teatree db query 'select 1'",
            "t3 teatree worker status",
        ],
    )
    def test_colleague_run_is_refused_every_bridged_command(self, command: str) -> None:
        assert _denied(_decide(CoordinatorLimits(read_only=True), "Bash", {"command": command}))

    @pytest.mark.parametrize("tool", ["agent_mailbox_send", "escalate", "review_post_comment", "config_setting_set"])
    def test_colleague_run_is_refused_an_mcp_write_tool(self, tool: str) -> None:
        assert _denied(_decide(CoordinatorLimits(read_only=True), f"mcp__plugin_t3_teatree__{tool}", {}))

    def test_admin_run_is_unchanged(self) -> None:
        admin = CoordinatorLimits()

        assert not _denied(_decide(admin, "Bash", {"command": "ls /tmp"}))
        assert not _denied(_decide(admin, "Bash", {"command": "t3 teatree live list"}))
        assert not _denied(_decide(admin, "mcp__plugin_t3_teatree__agent_mailbox_send", {}))
        assert _denied(_decide(admin, "Bash", {"command": "git reset --hard HEAD~3"}))


def _shell(limits: CoordinatorLimits, command: str) -> dict[str, Any]:
    return _decide(limits, "Bash", {"command": command})


class TestColleagueRunShellIsLimitedToReadCommands:
    @pytest.mark.parametrize(
        "command",
        [
            "ls /tmp",
            "cat /tmp/notes.txt",
            "grep -n word /tmp/notes.txt",
            "git status",
            "git log --oneline",
            "git diff",
            "ls /tmp | grep notes",
        ],
    )
    def test_colleague_run_shell_runs_the_read_commands(self, command: str) -> None:
        assert not _denied(_shell(CoordinatorLimits(read_only=True), command))

    @pytest.mark.parametrize(
        "command",
        [
            "python -c 'print(1)'",
            "python3 -m teatree.cli",
            "sh -c 'ls'",
            "bash -c ls",
            "env",
            "env ls",
            "uv run pytest",
            "xargs ls",
            "nice ls",
            "./t3 teatree live list",
            "t3 teatree live list",
            "find . -exec cat x ;",
            "find . -name x -delete",
            "sed -i s/a/b/ notes.txt",
            "git merge main",
            "gh pr merge 5",
        ],
    )
    def test_colleague_run_shell_is_refused_a_launcher_an_exec_flag_or_a_write(self, command: str) -> None:
        assert _denied(_shell(CoordinatorLimits(read_only=True), command))

    @pytest.mark.parametrize(
        "command",
        ["ls > /tmp/out", "ls >> /tmp/out", "cat < /tmp/notes.txt", "ls >/dev/null", "ls 2>&1", "ls 2>/dev/null"],
    )
    def test_colleague_run_shell_is_refused_any_redirection(self, command: str) -> None:
        assert _denied(_shell(CoordinatorLimits(read_only=True), command))

    @pytest.mark.parametrize("command", ["$X ls", "ls $(pwd)", "ls `pwd`", "ls &", "eval ls", "ls; $X"])
    def test_colleague_run_shell_is_refused_a_command_it_cannot_resolve(self, command: str) -> None:
        assert _denied(_shell(CoordinatorLimits(read_only=True), command))

    def test_admin_run_shell_keeps_the_broader_set(self) -> None:
        admin = CoordinatorLimits()

        assert not _denied(_shell(admin, "ls >/dev/null"))
        assert not _denied(_shell(admin, "ls 2>&1"))
        assert not _denied(_shell(admin, "t3 teatree live list"))
        assert not _denied(_shell(admin, "python -c 'print(1)'"))
        assert _denied(_shell(admin, "git reset --hard HEAD~3"))


class TestTheRunsRecordedLevelDecidesTheLimit(TestCase):
    def _options(self, **origin: str):
        ticket = Ticket.objects.create()
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket),
            phase="coordinating",
            slack_origin=origin,
        )
        return _build_options(task, "ctx", phase="coordinating", skills=[])

    @staticmethod
    def _limits(options) -> CoordinatorLimits:
        return options.hooks["PreToolUse"][0].hooks[0].__self__

    def test_an_admin_run_gets_the_ordinary_floor(self) -> None:
        assert self._limits(self._options(asker_level="admin")).read_only is False

    def test_a_colleague_run_gets_the_read_only_floor(self) -> None:
        assert self._limits(self._options(asker_level="colleague")).read_only is True

    def test_a_run_with_no_recorded_level_gets_the_read_only_floor(self) -> None:
        assert self._limits(self._options()).read_only is True

    def test_a_run_with_an_unrecognised_level_gets_the_read_only_floor(self) -> None:
        assert self._limits(self._options(asker_level="owner")).read_only is True

    def test_a_colleague_run_mounts_only_user_scoped_message_writes(self) -> None:
        ticket = Ticket.objects.create()
        task = Task.objects.create(
            ticket=ticket,
            session=Session.objects.create(ticket=ticket),
            phase="coordinating",
            slack_origin={"asker_level": "colleague"},
        )

        options = _build_options(task, "ctx", phase="coordinating", skills=[])

        args = options.mcp_servers["teatree"]["args"]
        assert "--read-only" in args
        assert {args[index + 1] for index, arg in enumerate(args) if arg == "--allow-write"} == OWN_MESSAGE_WRITES


class TestOnlyAnAdminLevelMayControl:
    @pytest.mark.parametrize(
        ("context", "expected"),
        [
            ({"asker_level": "admin"}, True),
            ({"asker_level": "colleague"}, False),
            ({"asker_level": ""}, False),
            ({}, False),
        ],
    )
    def test_admin_is_the_one_level_that_may_control(self, context: dict, *, expected: bool) -> None:
        assert asker_is_admin(cast("Any", context)) is expected
