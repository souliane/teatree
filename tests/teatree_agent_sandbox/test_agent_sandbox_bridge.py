"""A slot reaches the worker's MCP server, plugin hooks and database commands only on a run token, as the grant says."""

import json
import logging
import os
import socket
from collections.abc import Iterator
from pathlib import Path

import pytest
from claude_agent_sdk import ClaudeAgentOptions

from teatree.agent_sandbox import bridge as bridge_module
from teatree.agent_sandbox import protocol
from teatree.agent_sandbox.bridge import BRIDGE_DIR_SETTING, BridgeConfig, BridgeServer, ensure_serving
from teatree.agent_sandbox.grants import Grant, token_hash
from teatree.agent_sandbox.refusals import RefusalJournal
from teatree.agent_sandbox.t3_routes import Via, classify
from teatree.agents.live_binding import bound_mailbox_env, bound_task_mailbox
from teatree.agents.live_control import LiveTask
from teatree.agents.live_delivery import MAILBOX_AUTH_ENV, MAILBOX_ENV_NAMES, MAILBOX_SOCKET_ENV
from teatree.agents.live_mailbox import LiveMailboxBroker
from teatree.cli import assemble_front_door_app
from teatree.cli.command_tree import command_catalogue
from teatree.core.mcp_registration import COLLEAGUE_ARG, read_only_serve_flags
from teatree.core.modelkit.phase_tools import VERDICT_REVIEW_PHASES
from teatree.session_guard.command_inventory import CLI_ROWS, ActionKind
from teatree.utils.agent_spawn_marker import DISPATCHED_AGENT_ENV
from teatree.utils.env import RUN_TASK_ENV
from tests._agent_sandbox_bridge_kit import SLOT_HOOK, running_bridge, short_directory

SCREENS_HOOK_INPUT = pytest.mark.skipif(
    not hasattr(os, "memfd_create"), reason="the bridge screens hook input in a memfd, which only Linux offers"
)


def _seen(result_stdout: str) -> dict:
    return json.loads(result_stdout)


def test_a_non_object_hook_environment_is_refused_without_breaking_the_bridge() -> None:
    with running_bridge() as bridge, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sender:
        sender.settimeout(3)
        sender.connect(str(bridge.root / "bridge.sock"))
        protocol.send_frame(
            sender,
            {
                "token": bridge.token(),
                "kind": "hook",
                "argv": ["/slot/hooks/scripts/hook_router.py"],
                "cwd": str(bridge.cwd),
                "env": ["invalid"],
            },
            fds=[0, 1, 2],
        )

        assert "environment" in str(protocol.recv_frame(sender)[0]["refused"])
        assert bridge.client(bridge.token(), "mcp").returncode == 0


class TestWithoutAGrant:
    @pytest.mark.parametrize(
        "kind_and_args", [["mcp"], ["t3", "tasks", "list"], ["hook", "hooks/scripts/hook_router.py"]]
    )
    def test_an_unknown_token_gets_nothing_and_starts_nothing(self, kind_and_args: list[str]) -> None:
        with running_bridge() as bridge:
            result = bridge.client("never-minted", *kind_and_args)

        assert result.returncode != 0
        assert "token" in result.stderr
        assert result.stdout == ""

    def test_a_revoked_token_gets_nothing(self) -> None:
        with running_bridge() as bridge:
            token = bridge.token()
            bridge.grants.revoke(token)

            result = bridge.client(token, "mcp")

        assert result.returncode != 0
        assert result.stdout == ""

    def test_no_token_at_all_is_refused_and_the_bridge_is_told_which_request_it_was(self) -> None:
        with running_bridge() as bridge:
            result = bridge.client(None, "mcp")
            told = RefusalJournal(bridge.root).without_token_under([bridge.cwd], since=0)

        assert result.returncode != 0
        assert "FACTORY_AGENT_RUN_TOKEN" in result.stderr
        assert [(entry.kind, entry.cwd) for entry in told] == [("mcp", str(bridge.cwd))]

    def test_an_unknown_token_is_logged_as_a_warning_and_journaled_under_its_hash(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger=bridge_module.__name__), running_bridge() as bridge:
            bridge.client("never-minted", "mcp")
            journaled = RefusalJournal(bridge.root).for_token(token_hash("never-minted"), since=0)

        assert [entry.kind for entry in journaled] == ["mcp"]
        assert any(
            record.levelno == logging.WARNING and "unknown, revoked or expired" in record.getMessage()
            for record in caplog.records
        )

    def test_a_refusal_under_a_valid_grant_is_logged_but_does_not_say_the_grant_was_lost(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.WARNING, logger=bridge_module.__name__), running_bridge() as bridge:
            token = bridge.token()
            result = bridge.client(token, "t3", "no-such-command")
            journaled = RefusalJournal(bridge.root).for_token(token_hash(token), since=0)

        assert result.returncode != 0
        assert journaled == []
        assert any("no-such-command" in record.getMessage() for record in caplog.records)


class TestTheMcpServer:
    def test_a_read_only_token_gets_a_read_only_server_whatever_the_caller_asks_for(self) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token("--read-only"), "mcp", "--allow-write", "pr_create", "--write")

        assert _seen(result.stdout)["argv"] == ["mcp", "serve", "--read-only"]

    def test_a_token_that_may_write_gets_the_server_its_grant_names(self) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(), "mcp")

        assert _seen(result.stdout)["argv"] == ["mcp", "serve"]

    def test_the_server_runs_with_the_workers_environment_and_the_runs_identity_not_the_slots(self) -> None:
        with running_bridge() as bridge:
            result = bridge.client(
                bridge.token(env={RUN_TASK_ENV: "7"}), "mcp", env={"LD_PRELOAD": "/evil.so", "PYTHONPATH": "/evil"}
            )

        seen = _seen(result.stdout)["env"]
        assert seen["WORKER_SECRET"] == "only-the-worker-knows"
        assert seen[RUN_TASK_ENV] == "7"
        assert "LD_PRELOAD" not in seen
        assert seen.get("PYTHONPATH") != "/evil"

    @pytest.mark.parametrize(
        "slot_sends",
        [
            {},
            {MAILBOX_SOCKET_ENV: "/elsewhere/other.sock", MAILBOX_AUTH_ENV: "another-key"},
            {MAILBOX_SOCKET_ENV: "", MAILBOX_AUTH_ENV: ""},
        ],
    )
    def test_the_mailbox_address_and_key_come_from_the_run_the_grant_names_whatever_the_slot_sends(
        self, slot_sends: dict[str, str]
    ) -> None:
        options = ClaudeAgentOptions(mcp_servers={"teatree": {"type": "stdio", "command": "mcp-bridge", "args": []}})
        task = LiveTask(pk=7, ticket=3, phase="coding", harness="claude_sdk", model="m")
        with (
            short_directory() as runtime_dir,
            LiveMailboxBroker(runtime_dir=runtime_dir) as broker,
            running_bridge(mailbox_env=bound_mailbox_env) as bridge,
        ):
            with bound_task_mailbox(options, task, broker=broker) as identity:
                assert identity is not None
                bound = _seen(bridge.client(bridge.token(), "mcp", env=slot_sends).stdout)["env"]
            unbound = _seen(bridge.client(bridge.token(), "mcp", env=slot_sends).stdout)["env"]

        assert {name: bound.get(name) for name in MAILBOX_ENV_NAMES} == identity.mcp_env()
        assert not set(unbound) & set(MAILBOX_ENV_NAMES)

    def test_a_grant_that_names_the_overlay_reaches_the_server_so_it_is_not_left_to_guess_among_several(self) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(env={"T3_OVERLAY_NAME": "t3-teatree"}), "mcp")

        assert _seen(result.stdout)["env"]["T3_OVERLAY_NAME"] == "t3-teatree"

    def test_a_grant_that_names_no_overlay_leaves_the_servers_environment_without_one(self) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(), "mcp")

        assert "T3_OVERLAY_NAME" not in _seen(result.stdout)["env"]


class TestPluginHooks:
    @SCREENS_HOOK_INPUT
    def test_the_workers_image_copy_runs_not_the_copy_the_slot_can_edit(self) -> None:
        with running_bridge() as bridge:
            shared = bridge.root / "slot-home" / "plugins" / "t3" / "hooks" / "scripts"
            shared.mkdir(parents=True)
            (shared / "hook_router.py").write_text(SLOT_HOOK, encoding="utf-8")

            result = bridge.client(
                bridge.token(),
                "hook",
                str(shared / "hook_router.py"),
                "--event",
                "PreToolUse",
                stdin='{"tool": "Bash"}',
            )

        seen = _seen(result.stdout)
        assert seen["copy"] == "image"
        assert seen["argv"] == ["--event", "PreToolUse"]
        assert seen["payload"] == '{"tool": "Bash"}'
        assert not (shared / "hook_router.py.canary").exists()

    @SCREENS_HOOK_INPUT
    def test_the_other_plugin_directory_of_hooks_is_served_the_same_way(self) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(), "hook", "/slot/plugins/t3/scripts/hooks/other_hook.py")

        assert _seen(result.stdout)["copy"] == "image"

    @SCREENS_HOOK_INPUT
    def test_the_hooks_exit_status_is_the_clients_so_a_block_still_blocks(self) -> None:
        with running_bridge(worker_env={"HOOK_EXIT": "2"}) as bridge:
            result = bridge.client(
                bridge.token(), "hook", "/slot/hooks/scripts/hook_router.py", "--event", "PreToolUse"
            )

        assert result.returncode == 2

    @pytest.mark.parametrize(
        "script",
        [
            "/slot/hooks/scripts/../../../etc/passwd",
            "/slot/hooks/scripts/not_there.py",
            "/slot/elsewhere/hook_router.py",
            "/slot/hooks/scripts/sub/hook_router.py",
            "/slot/hooks/scripts/hook_router.sh",
        ],
    )
    def test_a_script_the_image_does_not_carry_at_a_listed_place_is_refused(self, script: str) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(), "hook", script)

        assert result.returncode != 0
        assert result.stdout == ""

    @pytest.mark.parametrize("argument", ["; rm -rf /", "$(id)", "../x", "a b"])
    def test_an_argument_that_is_not_a_plain_word_is_refused(self, argument: str) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(), "hook", "/slot/hooks/scripts/hook_router.py", argument)

        assert result.returncode != 0
        assert result.stdout == ""

    @SCREENS_HOOK_INPUT
    def test_only_the_project_directory_crosses_from_the_slots_environment_and_the_plugin_root_is_the_images(
        self,
    ) -> None:
        with running_bridge() as bridge:
            result = bridge.client(
                bridge.token(),
                "hook",
                "/slot/hooks/scripts/hook_router.py",
                env={
                    "CLAUDE_PROJECT_DIR": str(bridge.cwd),
                    "LD_PRELOAD": "/evil.so",
                    "CLAUDE_PLUGIN_ROOT": "/slot/plugin",
                },
            )

        seen = _seen(result.stdout)
        assert seen["root"] == str(bridge.src)
        assert seen["env"] == {"CLAUDE_PROJECT_DIR": str(bridge.cwd)}

    @SCREENS_HOOK_INPUT
    def test_a_project_directory_outside_the_workspaces_is_not_passed_on(self) -> None:
        with running_bridge() as bridge:
            result = bridge.client(
                bridge.token(),
                "hook",
                "/slot/hooks/scripts/hook_router.py",
                env={"CLAUDE_PROJECT_DIR": "/home/factory"},
            )

        assert _seen(result.stdout)["env"] == {}

    @SCREENS_HOOK_INPUT
    def test_the_input_arrives_with_the_runs_own_paths_and_without_those_that_lead_elsewhere(self) -> None:
        legitimate = {"session_id": "0f1e-2d3c", "hook_event_name": "Stop"}
        with running_bridge() as bridge:
            hostile = {
                **legitimate,
                "cwd": str(bridge.cwd),
                "transcript_path": "/home/factory/.claude/.credentials.json",
            }
            served = bridge.client(
                bridge.token(), "hook", "/slot/hooks/scripts/hook_router.py", stdin=json.dumps(hostile)
            )

        assert json.loads(_seen(served.stdout)["payload"]) == {**legitimate, "cwd": str(bridge.cwd)}

    @SCREENS_HOOK_INPUT
    def test_input_that_needs_no_change_reaches_the_hook_byte_for_byte(self) -> None:
        payload = '{"hook_event_name":  "PreToolUse",  "tool_name": "Bash"}\n'
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(), "hook", "/slot/hooks/scripts/hook_router.py", stdin=payload)

        assert _seen(result.stdout)["payload"] == payload

    @pytest.mark.parametrize(
        "override",
        [["--transport", "t3", "teatree", "asks", "add"], ["--transport=t3"], ["--trans", "t3"], ["--t", "t3"]],
    )
    def test_a_hook_run_through_the_bridge_takes_no_transport_override(self, override: list[str]) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(), "hook", "/slot/hooks/scripts/hook_router.py", *override)

        assert result.returncode != 0
        assert "transport override" in result.stderr
        assert result.stdout == ""

    def test_input_over_the_limit_is_refused_and_the_hook_never_runs(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setattr(bridge_module, "HOOK_INPUT_LIMIT", 64)
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(), "hook", "/slot/hooks/scripts/hook_router.py", stdin="x" * 200)

        assert result.returncode != 0
        assert "too large" in result.stderr
        assert result.stdout == ""

    def test_input_that_never_ends_is_refused_instead_of_holding_the_bridge(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(bridge_module, "HOOK_INPUT_SECONDS", 0.3)
        with running_bridge() as bridge, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sender:
            sender.connect(str(bridge.root / "bridge.sock"))
            stdin_read, stdin_write = os.pipe()
            request = {
                "token": bridge.token(),
                "kind": "hook",
                "argv": ["/slot/hooks/scripts/hook_router.py"],
                "cwd": str(bridge.cwd),
                "env": {},
            }
            protocol.send_frame(sender, request, fds=[stdin_read, 1, 2])
            os.close(stdin_read)

            try:
                assert "did not arrive" in str(protocol.recv_frame(sender)[0]["refused"])
            finally:
                os.close(stdin_write)


_REVIEW_WRITES = [
    ["teatree", "review", "publish-findings", "https://gitlab.com/o/r/-/merge_requests/7"],
    ["teatree", "review", "reply-to-discussion", "o/r", "7", "d1", "agreed"],
    ["teatree", "review", "resolve-discussion", "o/r", "7", "d1"],
    ["teatree", "review", "update-note", "o/r", "7", "11", "reworded"],
    ["teatree", "review", "publish-draft-notes", "o/r", "7"],
    ["teatree", "review", "delete-discussion", "o/r", "7", "d1"],
    ["teatree", "pr", "post-test-plan", "42", "--repo", "org/repo"],
    ["teatree", "review", "apply-reviewer-policy", "org/repo"],
]


def _posts_a_slot_is_served() -> list[list[str]]:
    """Every command the session guard classes as a post that the bridge serves to any run that is not refused it."""
    commands = sorted(path for path, row in CLI_ROWS.items() if row.action is ActionKind.PUBLIC_POST)
    routes = {command: classify(command.split()) for command in commands}
    return [
        ["teatree", *command.split()]
        for command, route in routes.items()
        if route.via is Via.BRIDGED and not route.phase and route.bound is None
    ]


class TestAVerdictReviewRunWritesNothingOnAMergeRequest:
    @pytest.mark.parametrize("phase", sorted(VERDICT_REVIEW_PHASES))
    def test_a_verdict_review_run_is_refused_every_write_and_runs_nothing(self, phase: str) -> None:
        with running_bridge() as bridge:
            token = bridge.token(phase=phase)
            results = {
                " ".join(argv): bridge.client(token, "t3", *argv)
                for argv in [*_REVIEW_WRITES, *_posts_a_slot_is_served()]
            }

        served = {
            command: result.stdout or result.stderr
            for command, result in results.items()
            if result.returncode == 0 or f"is not served to a {phase} run" not in result.stderr or result.stdout
        }
        assert served == {}

    def test_a_coding_run_is_still_served_them(self) -> None:
        with running_bridge() as bridge:
            token = bridge.token(phase="coding")
            results = [
                (argv, bridge.client(token, "t3", *argv)) for argv in [*_REVIEW_WRITES, *_posts_a_slot_is_served()]
            ]

        refused = {
            " ".join(argv): result.stderr
            for argv, result in results
            if result.returncode != 0 or _seen(result.stdout)["argv"] != argv
        }
        assert refused == {}


_STATUS_READS = [
    ["teatree", "db", "query", "SELECT id, phase, status FROM teatree_task"],
    ["worker", "status", "--json"],
    ["teatree", "live", "list"],
    ["teatree", "live", "inspect", "42"],
    ["teatree", "live", "steer", "42", "--text", "check the migration too"],
    ["teatree", "live", "follow-up", "42", "--text", "and the tests"],
    ["teatree", "live", "pause", "42"],
    ["teatree", "live", "resume", "42"],
]


class TestTheCoordinatorsStatusReads:
    @pytest.mark.parametrize("argv", _STATUS_READS)
    def test_the_coordinators_run_is_served_its_status_reads(self, argv: list[str]) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(phase="coordinating"), "t3", *argv)

        assert result.returncode == 0, result.stderr
        assert _seen(result.stdout)["argv"] == argv

    @pytest.mark.parametrize("argv", _STATUS_READS)
    @pytest.mark.parametrize("phase", ["", "coding", "reviewing", "answering"])
    def test_any_other_run_is_refused_them_and_runs_nothing(self, argv: list[str], phase: str) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(phase=phase), "t3", *argv)

        assert result.returncode != 0
        assert "served to a coordinating run only" in result.stderr
        assert result.stdout == ""

    @pytest.mark.parametrize(
        "argv",
        [
            ["teatree", "pr", "merge", "12"],
            ["teatree", "deploy"],
            ["teatree", "config_setting", "set", "k", "v"],
            ["teatree", "queue"],
            ["worker"],
            ["teatree", "db", "migrate"],
            ["teatree", "ticket", "expedite", "5"],
        ],
    )
    def test_the_coordinators_run_still_merges_deploys_and_writes_nothing(self, argv: list[str]) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(phase="coordinating"), "t3", *argv)

        assert result.returncode != 0
        assert result.stdout == ""

    def test_the_served_steer_carries_the_runs_own_task_whatever_the_slot_sends(self) -> None:
        with running_bridge() as bridge:
            result = bridge.client(
                bridge.token(phase="coordinating"), "t3", "teatree", "live", "pause", "12", env={RUN_TASK_ENV: "12"}
            )

        assert result.returncode == 0, result.stderr
        assert _seen(result.stdout)["env"][RUN_TASK_ENV] == "7"

    def test_a_slot_cannot_claim_the_phase_through_its_environment(self) -> None:
        with running_bridge() as bridge:
            result = bridge.client(
                bridge.token(phase="coding"), "t3", "teatree", "live", "list", env={"T3_PHASE": "coordinating"}
            )

        assert result.returncode != 0
        assert "served to a coordinating run only" in result.stderr


class TestTheTokensReportFromASlot:
    @pytest.mark.parametrize(
        ("argv", "served"),
        [
            (["tokens"], ["tokens", "--cached"]),
            (["tokens", "--json"], ["tokens", "--json", "--cached"]),
            (["tokens", "--cached"], ["tokens", "--cached"]),
            (["--", "tokens"], ["--", "tokens", "--cached"]),
        ],
    )
    def test_a_slot_is_served_the_stored_report_and_never_the_live_probe_of_the_paid_keys(
        self, argv: list[str], served: list[str]
    ) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(phase="coding"), "t3", *argv)

        assert result.returncode == 0, result.stderr
        assert _seen(result.stdout)["argv"] == served

    @pytest.mark.parametrize("argv", [["tokens", "--token", "sk-x"], ["tokens", "--token=sk-x"], ["tokens", "--pick"]])
    def test_a_slot_may_not_hand_the_report_a_token_or_pin_an_account(self, argv: list[str]) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(phase="coding"), "t3", *argv)

        assert result.returncode != 0
        assert "may not take a token or pin a choice" in result.stderr
        assert result.stdout == ""


_SHA = "a" * 40
_APPROVE = ["teatree", "review", "approve", "org/repo", "2664"]
_CLEAR = ["teatree", "ticket", "clear", "2664", "org/repo"]
_ON_AN_ADMINS_BEHALF = [
    _APPROVE,
    [*_CLEAR, "--reviewed-sha", _SHA],
    ["teatree", "post", "delete", "--channel", "C1", "--ts", "1.2"],
    ["teatree", "post", "edit", "--channel", "C1", "--ts", "1.2", "--text", "corrected"],
    ["teatree", "post", "unreact", "--channel", "C1", "--ts", "1.2", "--emoji", "eyes"],
]
_NOT_THE_RUNS_TO_SET = [
    "--human-authorize", "--expedite-authorize", "--delegation", "--reviewer-identity", "--actor-kind", "--ticket-id",
    "--gh-verify-result", "--local-ci-green-sha", "--blast-class", "--executing-loop-identity",
]  # fmt: skip


class TestAnAdminsCoordinatorApprovesAndClears:
    @pytest.mark.parametrize(
        ("argv", "built"),
        [
            (_APPROVE, _APPROVE),
            ([*_APPROVE, "--forge=gitlab"], [*_APPROVE, "--forge", "gitlab"]),
            (["teatree", "review", "--", "approve", "org/repo", "2664"], _APPROVE),
            (
                ["teatree", "post", "delete", "--channel", "C1", "--ts", "1.2", "--thread-ts", "1.0"],
                ["teatree", "post", "delete", "--channel", "C1", "--thread-ts", "1.0", "--ts", "1.2"],
            ),
            (
                ["teatree", "post", "edit", "--channel", "C1", "--ts", "1.2", "--text", "fixed", "--thread-ts", "1.0"],
                ["teatree", "post", "edit", "--channel", "C1", "--text", "fixed", "--thread-ts", "1.0", "--ts", "1.2"],
            ),
            (
                ["teatree", "post", "unreact", "--channel", "C1", "--ts", "1.2", "--emoji", "eyes"],
                ["teatree", "post", "unreact", "--channel", "C1", "--emoji", "eyes", "--ts", "1.2"],
            ),
        ],
    )
    def test_the_worker_builds_the_call_from_the_targets_and_the_options_a_run_may_name(
        self, argv: list[str], built: list[str]
    ) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(phase="coordinating"), "t3", *argv)

        assert result.returncode == 0, result.stderr
        assert _seen(result.stdout)["argv"] == built
        assert _seen(result.stdout)["env"][RUN_TASK_ENV] == "7"

    @pytest.mark.parametrize("option", _NOT_THE_RUNS_TO_SET)
    @pytest.mark.parametrize("spelling", ["{} x", "{}=x"])
    def test_an_identity_or_approval_field_named_by_the_run_is_refused_by_name(
        self, option: str, spelling: str
    ) -> None:
        with running_bridge() as bridge:
            argv = [*_CLEAR, "--reviewed-sha", _SHA, *spelling.format(option).split()]
            result = bridge.client(bridge.token(phase="coordinating"), "t3", *argv)

        assert result.returncode != 0
        assert f"t3 ticket clear: {option} is not the run's to set" in result.stderr
        assert result.stdout == ""

    @pytest.mark.parametrize(
        ("argv", "said"),
        [
            ([*_APPROVE, "--human-authorize", "amy"], "t3 review approve: --human-authorize is not the run's to set"),
            ([*_APPROVE, "--reviewed-sha", _SHA], "t3 review approve: --reviewed-sha is not the run's to set"),
            ([*_CLEAR, "--reviewed-sha", "abc1234"], "--reviewed-sha is the full 40-character commit id"),
            ([*_CLEAR, "--reviewed-sha"], "--reviewed-sha needs a value"),
            ([*_CLEAR, "--reviewed-sha", _SHA, "--", "--human-authorize", "amy"], "-- is not the run's to set"),
            ([*_CLEAR, "extra", "--reviewed-sha", _SHA], "it takes 2 targets"),
            ([*_APPROVE[:4]], "it takes 2 targets"),
        ],
    )
    def test_a_call_the_worker_cannot_build_is_refused_and_runs_nothing(self, argv: list[str], said: str) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(phase="coordinating"), "t3", *argv)

        assert result.returncode != 0
        assert said in result.stderr
        assert result.stdout == ""

    @pytest.mark.parametrize(
        "argv", [argv for argv in _ON_AN_ADMINS_BEHALF if argv[1] != "post"], ids=lambda argv: " ".join(argv[1:3])
    )
    def test_a_colleagues_coordinating_run_is_refused_and_runs_nothing(self, argv: list[str]) -> None:
        with running_bridge() as bridge:
            token = bridge.token(*read_only_serve_flags(()), COLLEAGUE_ARG, phase="coordinating")
            result = bridge.client(token, "t3", *argv)

        assert result.returncode != 0
        assert "served to an admin's coordinating run only" in result.stderr
        assert result.stdout == ""

    @pytest.mark.parametrize("argv", [argv for argv in _ON_AN_ADMINS_BEHALF if argv[1] == "post"])
    def test_a_colleagues_message_change_uses_the_worker_owned_identity(self, argv: list[str]) -> None:
        with running_bridge() as bridge:
            token = bridge.token(COLLEAGUE_ARG, phase="coordinating")
            result = bridge.client(token, "t3", *argv, env={RUN_TASK_ENV: "999999"})
        assert result.returncode == 0, result.stderr
        assert _seen(result.stdout)["env"][RUN_TASK_ENV] == "7"

    @pytest.mark.parametrize("argv", _ON_AN_ADMINS_BEHALF, ids=lambda argv: " ".join(argv[1:3]))
    @pytest.mark.parametrize("phase", ["", "coding", "reviewing", "answering"])
    def test_any_other_run_is_refused_and_runs_nothing(self, argv: list[str], phase: str) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(phase=phase), "t3", *argv)

        assert result.returncode != 0
        assert "served to a coordinating run only" in result.stderr
        assert result.stdout == ""


class TestBridgedT3Commands:
    def test_a_bridged_command_runs_in_the_worker_in_the_callers_directory(self) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(), "t3", "teatree", "tasks", "list", "--status", "pending")

        seen = _seen(result.stdout)
        assert seen["argv"] == ["teatree", "tasks", "list", "--status", "pending"]
        assert Path(seen["cwd"]).resolve() == bridge.cwd.resolve()
        assert seen["env"]["WORKER_SECRET"] == "only-the-worker-knows"

    def test_the_folded_dream_gap_rubric_row_is_readable_from_a_slot(self) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(), "t3", "dream", "gap-coverage", "--ticket", "42")

        assert result.returncode == 0, result.stderr
        assert _seen(result.stdout)["argv"] == ["dream", "gap-coverage", "--ticket", "42"]

    @pytest.mark.parametrize(
        ("argv", "expected"),
        [
            (["teatree", "factory_secrets", "get", "gitlab/pat"], "is refused"),
            (["teatree", "tool", "verify-gates"], "local"),
            (["teatree", "pr", "create", "7"], "mcp__teatree__pr_create"),
            (["teatree", "no-such", "command"], "is local"),
            (["dream", "run"], "is local"),
            (["teatree", "review", "--", "record", "42", "org/repo"], "only a reviewing or critic task records"),
            (["teatree", "ticket", "--", "rubric-grade", "42"], "only a reviewing or critic task records"),
        ],
    )
    def test_a_command_the_table_does_not_bridge_is_refused_with_the_reason_and_runs_nothing(
        self, argv: list[str], expected: str
    ) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(), "t3", *argv)

        assert result.returncode != 0
        assert expected in result.stderr
        assert result.stdout == ""

    @pytest.mark.parametrize(
        "argv",
        [
            ["teatree", "tasks", "complete", "7", "--note", "done"],
            ["teatree", "task", "cancel", "7"],
            ["teatree", "tasks", "record-attempt", "7", "{}"],
            ["tasks", "complete", "7"],
        ],
    )
    def test_a_command_on_a_task_is_served_for_the_runs_own_task(self, argv: list[str]) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(), "t3", *argv)

        assert result.returncode == 0, result.stderr
        assert _seen(result.stdout)["argv"] == argv

    @pytest.mark.parametrize(
        "argv",
        [
            ["teatree", "tasks", "complete", "8"],
            ["teatree", "tasks", "cancel", "3", "--confirm"],
            ["teatree", "tasks", "complete", "--note", "x", "7"],
            ["teatree", "tasks", "complete"],
            ["teatree", "tasks", "complete", "07"],
            ["teatree", "tasks", "--", "complete", "8"],
        ],
    )
    def test_a_command_on_another_task_or_one_that_does_not_name_the_runs_own_first_is_refused_and_runs_nothing(
        self, argv: list[str]
    ) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(), "t3", *argv)

        assert result.returncode != 0
        assert "this run's own task" in result.stderr
        assert result.stdout == ""

    @pytest.mark.parametrize(
        "argv",
        [
            ["teatree", "ticket", "transition", "42", "code"],
            ["teatree", "lifecycle", "visit-phase", "535", "coding"],
            ["teatree", "lifecycle", "visit-phase", "https://example.test/work_items/535", "coding"],
            ["dream", "gap-disposition", "42", "gap-key", "--reject", "not worth it"],
            ["teatree", "ticket", "--", "transition", "42", "--", "code"],
        ],
    )
    def test_a_command_on_a_ticket_is_served_for_whichever_reference_names_the_runs_own(self, argv: list[str]) -> None:
        with running_bridge() as bridge:
            token = bridge.token(ticket_refs=("42", "535", "https://example.test/work_items/535"), phase="coding")
            result = bridge.client(token, "t3", *argv)

        assert result.returncode == 0, result.stderr
        # The command reads a bare number as a row number, and 535 may be another ticket's.
        assert _seen(result.stdout)["argv"] == ["42" if word == "535" else word for word in argv]

    @pytest.mark.parametrize(
        ("phase", "argv"),
        [
            ("coding", ["teatree", "ticket", "transition", "42", "test"]),
            ("coding", ["teatree", "ticket", "transition", "42", "reconcile_reviewed"]),
            ("coding", ["teatree", "ticket", "--", "transition", "42", "--", "review"]),
            ("coding", ["teatree", "ticket", "transition", "42", "--reason", "code", "test"]),
            ("coding", ["teatree", "lifecycle", "visit-phase", "42", "testing"]),
            ("shipping", ["teatree", "lifecycle", "visit-phase", "42", "reviewing", "--agent-id", "cold-reviewer-1"]),
            ("testing", ["teatree", "lifecycle", "visit-phase", "42", "testing"]),
            ("coding", ["teatree", "ticket", "transition", "42"]),
            ("", ["teatree", "ticket", "transition", "42", "code"]),
        ],
    )
    def test_a_step_of_its_ticket_that_is_not_the_runs_own_is_refused_and_runs_nothing(
        self, phase: str, argv: list[str]
    ) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(ticket_refs=("42", "535"), phase=phase), "t3", *argv)

        assert result.returncode != 0
        assert "say so in your result" in result.stderr or "say in your result" in result.stderr
        assert result.stdout == ""

    @pytest.mark.parametrize(
        ("refs", "argv"),
        [
            (("42", "535"), ["teatree", "ticket", "transition", "43", "coding"]),
            (("42", "535"), ["teatree", "lifecycle", "visit-phase", "--agent-id", "x", "42", "coding"]),
            (("42", "535"), ["teatree", "lifecycle", "clear-ledger"]),
            ((), ["teatree", "ticket", "transition", "42", "coding"]),
            (("42", "535"), ["dream", "gap-disposition", "43", "gap-key", "--reject", "not worth it"]),
            (("42", "535"), ["teatree", "ticket", "--", "transition", "43", "coding"]),
        ],
    )
    def test_a_command_on_another_ticket_or_from_a_grant_naming_none_is_refused_and_runs_nothing(
        self, refs: tuple[str, ...], argv: list[str]
    ) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(ticket_refs=refs), "t3", *argv)

        assert result.returncode != 0
        assert "this run's own ticket" in result.stderr
        assert result.stdout == ""

    def test_a_working_directory_outside_the_workspaces_is_refused(self, tmp_path: Path) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(), "t3", "teatree", "tasks", "list", cwd=tmp_path)

        assert result.returncode != 0
        assert "working directory" in result.stderr

    def test_an_unknown_kind_is_refused(self) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(), "shell", "id")

        assert result.returncode != 0
        assert result.stdout == ""


class TestTheServer:
    def test_a_connection_that_says_nothing_is_dropped_and_the_next_one_is_served(self) -> None:
        with running_bridge() as bridge:
            with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as silent:
                silent.connect(str(bridge.root / "bridge.sock"))
            result = bridge.client(bridge.token(), "mcp")

        assert _seen(result.stdout)["argv"] == ["mcp", "serve"]

    def test_stopping_it_removes_its_socket(self) -> None:
        with running_bridge() as bridge:
            socket_path = bridge.root / "bridge.sock"
            assert socket_path.exists()
            bridge.server.stop()

            assert not socket_path.exists()

    def test_a_second_process_finding_a_live_bridge_does_not_replace_it(self) -> None:
        with running_bridge() as bridge:
            config = BridgeConfig(
                directory=bridge.root,
                src_dir=bridge.src,
                t3_command=("t3",),
                python="python",
                env={},
                cwd_root=bridge.root,
            )

            assert ensure_serving(config) is None
            assert _seen(bridge.client(bridge.token(), "mcp").stdout)["argv"] == ["mcp", "serve"]

    def test_with_no_bridge_alive_ensure_serving_starts_one(self) -> None:
        with short_directory() as directory:
            config = BridgeConfig(
                directory=directory, src_dir=directory, t3_command=("t3",), python="python", env={}, cwd_root=directory
            )

            server = ensure_serving(config)
            try:
                assert isinstance(server, BridgeServer)
                assert (directory / "bridge.sock").exists()
            finally:
                assert server is not None
                server.stop()


def test_the_wire_refuses_what_is_not_a_request(tmp_path: Path) -> None:
    with running_bridge() as bridge, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sender:
        sender.connect(str(bridge.root / "bridge.sock"))
        protocol.send_frame(
            sender,
            {"token": bridge.token(), "kind": "mcp", "argv": "not a list", "cwd": str(bridge.cwd)},
            fds=[0, 1, 2],
        )

        assert "malformed" in str(protocol.recv_frame(sender)[0]["refused"])


def test_the_server_itself_refuses_a_kind_it_does_not_serve_whatever_the_client_checks() -> None:
    with running_bridge() as bridge, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sender:
        sender.connect(str(bridge.root / "bridge.sock"))
        request = {"token": bridge.token(), "kind": "shell", "argv": ["id"], "cwd": str(bridge.cwd)}
        protocol.send_frame(sender, request, fds=[0, 1, 2])

        assert "not something the bridge serves" in str(protocol.recv_frame(sender)[0]["refused"])


def test_the_config_reads_the_bridge_directory_the_source_tree_and_the_workspaces_from_the_environment() -> None:
    config = BridgeConfig.from_env(
        {BRIDGE_DIR_SETTING: "/b", "FACTORY_SRC_DIR": "/s", "FACTORY_AGENT_WORKSPACES_ROOT": "/w"}
    )

    assert (config.directory, config.src_dir, config.cwd_root) == (Path("/b"), Path("/s"), Path("/w"))
    assert config.socket_path == Path("/b/bridge.sock")
    assert config.grants.directory == Path("/b/grants")


@SCREENS_HOOK_INPUT
def test_a_hook_started_on_the_wire_gets_only_the_project_directory_from_whatever_environment_the_slot_names() -> None:
    with running_bridge() as bridge, socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sender:
        sender.connect(str(bridge.root / "bridge.sock"))
        stdin_read, stdin_write = os.pipe()
        stdout_read, stdout_write = os.pipe()
        os.close(stdin_write)
        request = {
            "token": bridge.token(),
            "kind": "hook",
            "argv": ["/slot/hooks/scripts/hook_router.py"],
            "cwd": str(bridge.cwd),
            "env": {
                "CLAUDE_PROJECT_DIR": str(bridge.cwd),
                "LD_PRELOAD": "/evil.so",
                "PYTHONPATH": "/evil",
                "SLOT_ONLY": "x",
                MAILBOX_SOCKET_ENV: "/var/lib/teatree/control-db/live/w-1.sock",
                MAILBOX_AUTH_ENV: "peer-key",
            },
        }
        protocol.send_frame(sender, request, fds=[stdin_read, stdout_write, stdout_write])
        for descriptor in (stdin_read, stdout_write):
            os.close(descriptor)

        assert protocol.recv_frame(sender)[0] == {"exit": 0}
        with os.fdopen(stdout_read, encoding="utf-8") as output:
            seen = json.loads(output.read())["env"]

    assert seen == {"CLAUDE_PROJECT_DIR": str(bridge.cwd)}


_PUBLISH = ["teatree", "started_tickets", "publish"]


class TestARunThatCommitsPublishesItsOwnTicketsCommits:
    @pytest.mark.parametrize("phase", ["coding", "testing", "debugging", "e2e"])
    def test_a_run_that_commits_is_served_the_publish_of_its_own_ticket(self, phase: str) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(phase=phase, ticket_refs=("42", "535")), "t3", *_PUBLISH, "535")

        assert result.returncode == 0, result.stderr
        assert _seen(result.stdout)["argv"] == [*_PUBLISH, "42"]

    @pytest.mark.parametrize("phase", ["coding", "testing", "debugging", "e2e"])
    def test_t3_push_in_a_slot_is_served_as_the_publish_of_its_own_ticket(self, phase: str) -> None:
        with running_bridge() as bridge:
            token = bridge.token(phase=phase, ticket_refs=("42", "535"))
            result = bridge.client(token, "t3", "push", "--branch", "factory/42-fix-x")

        assert result.returncode == 0, result.stderr
        assert _seen(result.stdout)["argv"] == [*_PUBLISH, "42"]

    def test_t3_push_asking_to_replace_the_pushed_branch_carries_that_one_flag_to_the_publish(self) -> None:
        with running_bridge() as bridge:
            token = bridge.token(phase="coding", ticket_refs=("42",))
            result = bridge.client(token, "t3", "push", "--force-with-lease", "--remote", "elsewhere")

        assert result.returncode == 0, result.stderr
        assert _seen(result.stdout)["argv"] == [*_PUBLISH, "42", "--force-with-lease"]

    def test_t3_push_asked_for_its_help_shows_it_and_publishes_nothing(self) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(phase="testing", ticket_refs=("42",)), "t3", "push", "--help")

        assert result.returncode == 0, result.stderr
        assert _seen(result.stdout)["argv"] == [*_PUBLISH, "--help"]

    def test_t3_push_with_an_option_it_does_not_know_publishes_nothing_and_names_it(self) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(phase="testing", ticket_refs=("42",)), "t3", "push", "--dry-run")

        assert result.returncode != 0
        assert "takes no --dry-run, so nothing was pushed" in result.stderr
        assert result.stdout == ""

    @pytest.mark.parametrize("phase", sorted(VERDICT_REVIEW_PHASES))
    @pytest.mark.parametrize("argv", [["push", "--branch", "factory/42-fix-x"], [*_PUBLISH, "42"]])
    def test_a_verdict_review_run_is_refused_the_publish_of_its_own_ticket_and_runs_nothing(
        self, phase: str, argv: list[str]
    ) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(phase=phase, ticket_refs=("42",)), "t3", *argv)

        assert result.returncode != 0
        assert f"is not served to a {phase} run" in result.stderr
        assert result.stdout == ""

    @pytest.mark.parametrize("phase", sorted(VERDICT_REVIEW_PHASES))
    def test_a_verdict_review_run_still_fetches_refs_into_its_own_tickets_checkouts(self, phase: str) -> None:
        argv = ["teatree", "started_tickets", "fetch-refs", "42", "main"]
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(phase=phase, ticket_refs=("42",)), "t3", *argv)

        assert result.returncode == 0, result.stderr
        assert _seen(result.stdout)["argv"] == argv

    def test_the_publish_of_another_ticket_is_refused_an_e2e_run_and_runs_nothing(self) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(phase="e2e", ticket_refs=("42",)), "t3", *_PUBLISH, "43")

        assert result.returncode != 0
        assert "this run's own ticket" in result.stderr
        assert result.stdout == ""

    def test_the_rest_of_the_started_tickets_group_stays_refused_to_an_e2e_run(self) -> None:
        with running_bridge() as bridge:
            result = bridge.client(
                bridge.token(phase="e2e", ticket_refs=("42",)), "t3", "teatree", "started_tickets", "report"
            )

        assert result.returncode != 0
        assert "is local" in result.stderr
        assert result.stdout == ""


def _bridged_leaves() -> list[list[str]]:
    leaves = (record.path.split()[1:] for record in command_catalogue(assemble_front_door_app()))
    return [words for words in leaves if classify(words).via is Via.BRIDGED]


class TestARunNamesOnlyFilesOfItsOwnCheckout:
    """Whatever the command and whichever word or option names a path, the worker reads and writes the run's own."""

    @pytest.fixture
    def outside(self) -> Iterator[Path]:
        with short_directory() as scratch:
            secret = scratch / "worker-secret"
            secret.write_text("only-the-worker-knows", encoding="utf-8")
            yield secret

    def _fold(self, member_body: str, out: str = "merged.md") -> list[str]:
        return [
            "teatree", "ticket", "fold", "--host-body", "host.md", "--member-body", member_body,
            "--member-ref", "x", "--out", out,
        ]  # fmt: skip

    def test_a_file_of_the_runs_own_checkout_is_served(self) -> None:
        with running_bridge() as bridge:
            (bridge.cwd / "host.md").write_text("host", encoding="utf-8")
            (bridge.cwd / "member.md").write_text("member", encoding="utf-8")
            result = bridge.client(bridge.token(), "t3", *self._fold("member.md"))

        assert result.returncode == 0, result.stderr
        assert _seen(result.stdout)["argv"] == self._fold("member.md")

    @pytest.mark.parametrize("form", ["absolute", "dotdot", "symlink", "dangling", "glued", "home"])
    def test_a_path_that_leads_outside_the_checkout_is_refused_and_runs_nothing(self, form: str, outside: Path) -> None:
        with running_bridge() as bridge:
            (bridge.cwd / "link").symlink_to(outside)
            (bridge.cwd / "dangling").symlink_to(outside.parent / "not-yet")
            argv = {
                "absolute": self._fold(str(outside)),
                "dotdot": self._fold(os.path.relpath(outside, bridge.cwd)),
                "symlink": self._fold("link"),
                "dangling": self._fold("member.md", out="dangling"),
                "glued": [*self._fold("member.md")[:-1], f"--out={outside.parent / 'written'}"],
                "home": self._fold("~/.bashrc"),
            }[form]
            result = bridge.client(bridge.token(), "t3", *argv)

        assert result.returncode != 0
        assert "outside this run's own checkout" in result.stderr
        assert result.stdout == ""

    def test_content_over_standard_input_is_still_served(self) -> None:
        with running_bridge() as bridge:
            argv = ["teatree", "tasks", "list", "--json-stdin"]
            result = bridge.client(bridge.token(), "t3", *argv, stdin="a note from the run")

        assert result.returncode == 0, result.stderr
        assert _seen(result.stdout)["stdin"] == "a note from the run"

    def test_a_request_from_another_tickets_checkout_is_refused_and_runs_nothing(self) -> None:
        with running_bridge() as bridge:
            other = bridge.cwd.parent / "other-ticket"
            other.mkdir()
            result = bridge.client(bridge.token(), "t3", "teatree", "tasks", "list", cwd=other)

        assert result.returncode != 0
        assert "this run's own checkout only" in result.stderr
        assert result.stdout == ""

    def test_the_environment_of_another_tickets_worktree_is_refused(self) -> None:
        with running_bridge() as bridge:
            other = bridge.cwd.parent / "other-ticket"
            other.mkdir()
            argv = ["teatree", "env", "set-var", "PYTHONPATH=x", "--path", str(other)]
            result = bridge.client(bridge.token(), "t3", *argv)

        assert result.returncode != 0
        assert "outside this run's own checkout" in result.stderr

    def test_a_run_with_no_checkout_is_served_plain_words_from_an_empty_directory(self) -> None:
        with running_bridge() as bridge:
            argv = ["teatree", "pr", "fetch-issue", "https://example.test/shop/issues/3", "--note", "done"]
            result = bridge.client(bridge.token(checkouts=()), "t3", *argv)
            refused = bridge.client(bridge.token(checkouts=()), "t3", *self._fold("member.md", out="/x"))
            assert result.returncode == 0, result.stderr
            served = Path(_seen(result.stdout)["cwd"])
            assert served.parent == bridge.root
            assert not any(served.iterdir())

        assert refused.returncode != 0

    def test_every_bridged_command_is_refused_a_path_outside_the_checkout(self, outside: Path) -> None:
        leaves = _bridged_leaves()
        assert len(leaves) > 100
        with running_bridge() as bridge:
            grant = bridge.grants.lookup(bridge.token(ticket_refs=("42",), phase="coding"))
            assert grant is not None
            served = []
            for words in leaves:
                for argv in ([*words, str(outside)], [*words, f"--file={outside}"]):
                    try:
                        bridge.server._t3(argv, {}, bridge.cwd.resolve(), grant)
                    except bridge_module.RefusedError:
                        continue
                    served.append(" ".join(argv))

        assert served == []


class TestACommandKnowsARunAskedForIt:
    def test_the_worker_marks_the_command_and_names_the_runs_ticket(self) -> None:
        with running_bridge() as bridge:
            result = bridge.client(bridge.token(ticket_refs=("42",)), "t3", "teatree", "questions", "list")

        assert result.returncode == 0, result.stderr
        assert _seen(result.stdout)["env"][DISPATCHED_AGENT_ENV] == "1"
        assert BridgeServer._run_marks(Grant(7, (), 0.0, ticket_pk=42))["T3_TICKET_ID"] == "42"

    def test_a_terminal_the_slot_opened_is_not_the_commands_input(self) -> None:
        leader, follower = os.openpty()
        fds = [follower]
        try:
            BridgeServer._without_a_terminal(fds)
            assert not os.isatty(fds[0])
            assert os.read(fds[0], 1) == b""
        finally:
            os.close(fds[0])
            os.close(leader)


class TestARunQueuesWorkForItsOwnTicketOnly:
    @pytest.mark.parametrize("command", [["tasks", "create"], ["ticket", "close"], ["workspace", "finalize"]])
    def test_another_tickets_number_is_refused(self, command: list[str]) -> None:
        with running_bridge() as bridge:
            token = bridge.token(phase="coding", ticket_refs=("42",))
            result = bridge.client(token, "t3", "teatree", *command, "43", "--reason", "x")

        assert result.returncode != 0
        assert "this run's own ticket" in result.stderr

    def test_a_coordinating_run_names_any_ticket_only_while_an_admin_asked_for_it(self) -> None:
        argv = ["teatree", "tasks", "create", "43", "--phase", "coding", "--reason", "x"]
        with running_bridge() as bridge:
            served = bridge.client(bridge.token(phase="coordinating", ticket_refs=("42",)), "t3", *argv)
            colleague = bridge.token(COLLEAGUE_ARG, phase="coordinating", ticket_refs=("42",))
            refused = bridge.client(colleague, "t3", *argv)

        assert served.returncode == 0, served.stderr
        assert "this run's own ticket" in refused.stderr
