"""The stdio MCP caller is the owner only when the launcher asks for it, on the workload that may serve them."""

import ast
import os
from collections.abc import Callable, Iterator
from contextlib import nullcontext
from dataclasses import replace
from pathlib import Path
from typing import Any, ClassVar
from unittest.mock import MagicMock, patch

import pytest
import typer
from asgiref.sync import async_to_sync
from claude_agent_sdk import ClaudeAgentOptions
from django.contrib.auth import get_user_model
from mcp.server.mcpserver.exceptions import ToolError
from typer.testing import CliRunner

import teatree
from teatree.agents.claude_lane import HARNESS_ENV_NAMES
from teatree.agents.coordinator_capabilities import ADMIN_RUN, COLLEAGUE_RUN
from teatree.agents.live_binding import bound_task_mailbox
from teatree.agents.live_control import LiveTask
from teatree.cli.mcp import serve
from teatree.core.mcp_registration import serve_flags_for_phase
from teatree.core.models import DeferredQuestion, McpCallAudit, Ticket
from teatree.core.session_identity import LOOP_RUNNER_SESSION_ID, RUNNER_PID_ENV, RUNNER_SESSION_ENV
from teatree.deployment_mode import MODE_SETTING
from teatree.mcp import services_slack, slack_read_scope
from teatree.mcp.access import LOCAL_ADMIN, LOCAL_COLLEAGUE, Caller, bridged_run_caller, current_caller, run_caller
from teatree.mcp.server import TeatreeMcpServer
from teatree.operators.operator_link import invite
from teatree.ops.models import Operator, UserSecret
from teatree.secret_store import pass_store
from teatree.secret_store.secret_registry import SLACK_USER_TOKENS
from teatree.secret_store.user_secret_ids import user_secret_id
from teatree.user_secrets import personal_slack
from teatree.user_secrets.personal_access import STDIO_PERSON_SETTING, stdio_person_key
from teatree.utils.agent_spawn_marker import DISPATCHED_AGENT_ENV, dispatched_agent_env
from tests.factories import TaskFactory, TicketFactory
from tests.teatree_mcp._call_tool_result import structured

pytestmark = [pytest.mark.django_db, pytest.mark.usefixtures("on_the_built_in_overlay", "factory_scene")]

AS_OWNER = "--as-owner"
PERSONAL = {MODE_SETTING: "personal"}
#: The environment of the one workload that may serve the owner.
OWNER_BOX = {**PERSONAL, STDIO_PERSON_SETTING: "admin"}
OWNER = "the-owner"
OWNER_KEY = f"gitlab:{OWNER}"
OWNER_TOKEN = "the-owner-own-value"
LINK = "https://acme.slack.com/archives/C0READABLE/p1700000000000100"
#: What a person's own launcher adds to `mcp serve` beside the owner flag.
SHIM_FLAGS = ["--read-only", "--allow-write", "ticket_start", "--allow-write", "task_create"]
AUTOMATION_NAMES = (DISPATCHED_AGENT_ENV, RUNNER_SESSION_ENV, RUNNER_PID_ENV, *HARNESS_ENV_NAMES)
LOOP_RUNNER = {RUNNER_SESSION_ENV: LOOP_RUNNER_SESSION_ID, RUNNER_PID_ENV: "4321"}

_APP = typer.Typer()
_APP.command()(serve)


@pytest.fixture(autouse=True)
def _an_exec_from_outside_for_a_person(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """No setting, no automation name, and a parent outside this process's namespace, as a container exec leaves it."""
    for name in (MODE_SETTING, STDIO_PERSON_SETTING, *AUTOMATION_NAMES):
        monkeypatch.delenv(name, raising=False)
    with patch.object(os, "getppid", return_value=0):
        yield


def _set(monkeypatch: pytest.MonkeyPatch, env: dict[str, str]) -> None:
    for name, value in env.items():
        monkeypatch.setenv(name, value)


class _Slack:
    def __init__(self) -> None:
        self.tokens_used: list[str] = []

    def get(self, method: str, _params: dict[str, str | int], *, token: str = "") -> dict[str, object]:
        self.tokens_used.append(token)
        if method == "users.info":
            return {"ok": True, "user": {"name": "owner"}}
        return {"ok": True, "messages": [{"ts": "1700000000.000100", "user": "U0OWNER", "text": "the invoice"}]}


@pytest.fixture
def slack() -> Iterator[_Slack]:
    """The owner as an instance holds them: its one admin, linked and invited, with their own Slack token connected."""
    Operator.objects.all().delete()
    user = get_user_model().objects.create_superuser(username="owner", email="", password=None)
    row = Operator.objects.create(gitlab_handle=OWNER, role="admin", slack_id="U0OWNER", user=user)
    invite(OWNER)
    UserSecret.objects.create(
        operator=row, kind="slack", container_id=user_secret_id("slack", OWNER), fingerprint="0" * 12
    )
    fake = _Slack()
    store = {SLACK_USER_TOKENS.instance(OWNER): OWNER_TOKEN}
    with (
        patch.object(personal_slack, "messaging_from_overlay", return_value=fake),
        patch.object(pass_store, "pass_or_default", side_effect=lambda entry, default="": store.get(entry, default)),
    ):
        yield fake


def _through_t3_mcp_serve[Answer](flags: list[str], ask: Callable[[TeatreeMcpServer], Answer]) -> Answer:
    """Run ``t3 mcp serve`` with *flags* and put *ask* where its stdio loop would run, as the caller it bound."""
    answers: list[Answer] = []
    with (
        patch("teatree.cli.mcp.ensure_django"),
        patch("teatree.cli.mcp.reap_orphaned_servers"),
        patch("teatree.cli.mcp.parent_death_watch", nullcontext),
        patch.object(TeatreeMcpServer, "run", autospec=True, side_effect=lambda server, _: answers.append(ask(server))),
    ):
        result = CliRunner().invoke(_APP, flags)
    assert result.exit_code == 0, result.output
    return answers[0]


def _call(server: TeatreeMcpServer, tool: str, arguments: dict[str, Any]) -> Any:
    try:
        return structured(async_to_sync(server.call_tool)(tool, arguments))
    except ToolError as refused:
        return str(refused)


def _who_reads_the_link(server: TeatreeMcpServer) -> tuple[Caller, Any]:
    return current_caller(), _call(server, "slack_read_link", {"permalink": LINK})


def _caller_of(flags: list[str]) -> Caller:
    return _through_t3_mcp_serve(flags, lambda _server: current_caller())


_DISPATCH_FLAGS = [
    *(serve_flags_for_phase(phase) for phase in ("coding", "reviewing", "shipping", "coordinating")),
    list(ADMIN_RUN.mcp_serve_flags),
    list(COLLEAGUE_RUN.mcp_serve_flags),
]


def _files_naming_the_owner_flag(root: Path) -> list[str]:
    """Every source file under *root* that spells the flag, names its constant, or asks for the owner outright."""
    naming = []
    for path in sorted(root.rglob("*")):
        if path.suffix not in {".py", ".json", ".toml", ".yaml", ".yml", ".sh"}:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        nodes = list(ast.walk(ast.parse(text))) if path.suffix == ".py" else []
        asks = any(
            isinstance(node, ast.keyword)
            and node.arg == "as_owner"
            and isinstance(node.value, ast.Constant)
            and node.value.value is True
            for node in nodes
        )
        constant = any("AS_OWNER_ARG" in {getattr(node, "id", ""), getattr(node, "name", "")} for node in nodes)
        if asks or constant or AS_OWNER in text:
            naming.append(path.relative_to(root).as_posix())
    return naming


class _BotsDirectMessages:
    _WITH: ClassVar[dict[str, str]] = {"D0CONFIGURED": "U0CONFIGURED", "D0OTHER": "U0OTHER"}

    def get(self, _method: str, params: dict[str, str]) -> dict[str, object]:
        channel = params["channel"]
        return {"ok": True, "channel": {"id": channel, "is_im": True, "user": self._WITH[channel]}}

    def fetch_channel_history_or_refuse(self, *, channel: str, limit: int) -> list[dict[str, object]]:
        return [{"channel": channel, "limit": limit}]


STDIO_LAUNCHES = [({}, []), (OWNER_BOX, [AS_OWNER]), ({**OWNER_BOX, **dispatched_agent_env()}, [AS_OWNER])]


class _Acme:
    def repo_project_paths(self) -> dict[str, str]:
        return {}

    def get_workspace_repos(self) -> list[str]:
        return ["api", "charts"]


class TestTheStdioCallerIsThePersonOnlyWhenAsked:
    @pytest.mark.parametrize("flags", [[AS_OWNER], [*SHIM_FLAGS, AS_OWNER]])
    def test_a_launch_that_asks_on_the_owner_s_workload_reads_a_slack_link_with_the_owner_s_own_token(
        self, monkeypatch: pytest.MonkeyPatch, slack: _Slack, flags: list[str]
    ) -> None:
        _set(monkeypatch, OWNER_BOX)

        caller, read = _through_t3_mcp_serve(flags, _who_reads_the_link)

        assert caller == replace(LOCAL_ADMIN, key=OWNER_KEY)
        assert [row["text"] for row in read] == ["the invoice"]
        assert set(slack.tokens_used) == {OWNER_TOKEN}
        assert not McpCallAudit.objects.exists()

    @pytest.mark.parametrize(
        ("env", "flags", "unchanged"),
        [
            (OWNER_BOX, [], LOCAL_ADMIN),
            (OWNER_BOX, SHIM_FLAGS, LOCAL_ADMIN),
            ({}, [AS_OWNER], LOCAL_ADMIN),
            ({STDIO_PERSON_SETTING: "admin"}, [AS_OWNER], LOCAL_ADMIN),
            ({**OWNER_BOX, MODE_SETTING: "unknown"}, [AS_OWNER], LOCAL_ADMIN),
            (PERSONAL, [AS_OWNER], LOCAL_ADMIN),
            ({**OWNER_BOX, STDIO_PERSON_SETTING: "off"}, [AS_OWNER], LOCAL_ADMIN),
            ({**OWNER_BOX, STDIO_PERSON_SETTING: ""}, [AS_OWNER], LOCAL_ADMIN),
            (OWNER_BOX, ["--colleague", AS_OWNER], LOCAL_COLLEAGUE),
            ({**OWNER_BOX, **LOOP_RUNNER}, [AS_OWNER], LOCAL_ADMIN),
        ],
    )
    def test_any_other_stdio_launch_calls_as_local_and_reads_nobody_s_slack(
        self, monkeypatch: pytest.MonkeyPatch, slack: _Slack, env: dict[str, str], flags: list[str], unchanged: Caller
    ) -> None:
        _set(monkeypatch, env)

        caller, read = _through_t3_mcp_serve(flags, _who_reads_the_link)

        assert caller is unchanged
        assert "the caller is not an active registered person" in read
        assert slack.tokens_used == []

    @pytest.mark.parametrize("value", ["1", ""])
    @pytest.mark.parametrize("name", AUTOMATION_NAMES)
    def test_an_automation_name_that_is_merely_there_keeps_the_caller_local(
        self, monkeypatch: pytest.MonkeyPatch, slack: _Slack, name: str, value: str
    ) -> None:
        _set(monkeypatch, {**OWNER_BOX, name: value})

        assert _caller_of([AS_OWNER]) is LOCAL_ADMIN

    @pytest.mark.parametrize(
        ("parent", "key"),
        [
            (0, OWNER_KEY),  # started from outside, as `kubectl exec` starts the owner's server
            (1, "local"),  # its parent ended and the namespace's first process took it over
            (4321, "local"),  # started by a process in the same namespace, an agent run among them
        ],
    )
    def test_only_a_server_started_from_outside_the_namespace_may_serve_the_owner(
        self, monkeypatch: pytest.MonkeyPatch, slack: _Slack, parent: int, key: str
    ) -> None:
        _set(monkeypatch, OWNER_BOX)

        with patch.object(os, "getppid", return_value=parent):
            assert _caller_of([AS_OWNER]).key == key

    @pytest.mark.parametrize("added", [[], [AS_OWNER]])
    @pytest.mark.parametrize("flags", _DISPATCH_FLAGS)
    def test_the_stdio_server_a_dispatch_launches_keeps_calling_as_local_even_if_it_asked(
        self, monkeypatch: pytest.MonkeyPatch, slack: _Slack, flags: list[str], added: list[str]
    ) -> None:
        _set(monkeypatch, OWNER_BOX)
        options = ClaudeAgentOptions(
            mcp_servers={"teatree": {"type": "stdio", "command": "t3", "args": ["mcp", "serve", *flags]}}
        )
        broker = MagicMock()
        broker.register.return_value = None
        task = LiveTask(pk=7, ticket=3, phase="coding", harness="claude_sdk", model="m")
        with bound_task_mailbox(options, task, broker=broker):
            launched = options.mcp_servers["teatree"]
        _set(monkeypatch, launched["env"])

        assert AS_OWNER not in launched["args"]
        assert _caller_of([*launched["args"][2:], *added]).key == "local"

    def test_no_source_that_dispatches_or_spawns_names_the_owner_flag(self, tmp_path: Path) -> None:
        assert _files_naming_the_owner_flag(Path(teatree.__file__).parent) == ["cli/mcp.py", "core/mcp_registration.py"]

        (tmp_path / "spawn.py").write_text(f"ARGS = ['mcp', 'serve', '{AS_OWNER}']\n", encoding="utf-8")
        (tmp_path / "wire.py").write_text("from x import AS_OWNER_ARG\nARGS = [AS_OWNER_ARG]\n", encoding="utf-8")
        (tmp_path / "ask.py").write_text("StdioLaunch(as_owner=True)\n", encoding="utf-8")
        (tmp_path / "servers.json").write_text(f'{{"args": ["{AS_OWNER}"]}}', encoding="utf-8")
        assert _files_naming_the_owner_flag(tmp_path) == ["ask.py", "servers.json", "spawn.py", "wire.py"]

    def test_the_network_server_refuses_the_owner_flag(self) -> None:
        with patch("teatree.cli.mcp.ensure_django"), patch("teatree.mcp.http_transport.serve_http") as serve_http:
            result = CliRunner().invoke(_APP, ["--http", "10.0.0.7:8765", AS_OWNER])

        assert result.exit_code != 0
        serve_http.assert_not_called()

    def test_a_run_served_by_the_worker_keeps_its_own_task_key(
        self, monkeypatch: pytest.MonkeyPatch, slack: _Slack
    ) -> None:
        task = TaskFactory(ticket=TicketFactory())
        before = [run_caller(task.pk, colleague=False), bridged_run_caller(task.pk, colleague=False)]
        _set(monkeypatch, OWNER_BOX)

        assert [run_caller(task.pk, colleague=False).key, bridged_run_caller(task.pk, colleague=False).key] == [
            caller.key for caller in before
        ]
        assert [caller.key for caller in before] == [f"task:{task.pk}"] * 2

    @pytest.mark.parametrize(
        ("admins", "key"),
        [
            ((), ""),
            ((("first-admin", False), ("second-admin", False)), ""),
            ((("first-admin", False), ("Second.Admin", True)), "gitlab:second.admin"),
            ((("Only.Admin", False),), "gitlab:only.admin"),
        ],
    )
    def test_the_owner_is_the_admin_the_registry_names_and_without_one_there_is_none(
        self, monkeypatch: pytest.MonkeyPatch, admins: tuple[tuple[str, bool], ...], key: str
    ) -> None:
        Operator.objects.all().delete()
        for number, (handle, holds_merge_pool) in enumerate(admins):
            Operator.objects.create(
                gitlab_handle=handle, role="admin", slack_id=f"U0ADMIN{number}", holds_merge_pool=holds_merge_pool
            )
        Operator.objects.create(gitlab_handle="a-colleague", role="collaborator", slack_id="U0COLLEAGUE")
        Operator.objects.create(gitlab_handle="gone-admin", role="admin", slack_id="U0GONE", active=False)
        _set(monkeypatch, OWNER_BOX)

        assert stdio_person_key() == key

    @pytest.mark.parametrize(("env", "flags"), STDIO_LAUNCHES)
    def test_an_admin_stdio_caller_reads_the_bot_s_direct_message_with_the_configured_user_whatever_its_key(
        self, monkeypatch: pytest.MonkeyPatch, env: dict[str, str], flags: list[str]
    ) -> None:
        Operator.objects.all().delete()
        Operator.objects.create(gitlab_handle=OWNER, role="admin", slack_id="U0OWNER")
        _set(monkeypatch, env)

        def read_both(server: TeatreeMcpServer) -> list[Any]:
            return [
                _call(server, "slack_channel_history", {"channel": channel}) for channel in ("D0CONFIGURED", "D0OTHER")
            ]

        with (
            patch.object(services_slack, "_client", return_value=_BotsDirectMessages()),
            patch.object(slack_read_scope, "resolve_user_id", return_value="U0CONFIGURED"),
        ):
            own, other = _through_t3_mcp_serve(flags, read_both)

        assert own == [{"channel": "D0CONFIGURED", "limit": 50}]
        assert "direct message between the bot and someone else" in other

    @pytest.mark.parametrize(("env", "flags"), STDIO_LAUNCHES)
    def test_no_stdio_caller_answers_an_owner_card(
        self, monkeypatch: pytest.MonkeyPatch, slack: _Slack, env: dict[str, str], flags: list[str]
    ) -> None:
        card = DeferredQuestion.objects.create(
            question="which way?",
            audience=DeferredQuestion.Audience.ADMIN_QUESTION,
            parked_task=TaskFactory(ticket=TicketFactory(requested_by=OWNER_KEY)),
        )
        _set(monkeypatch, env)

        answer = _through_t3_mcp_serve(
            flags, lambda server: _call(server, "question_answer", {"question_id": card.pk, "text": "left"})
        )

        card.refresh_from_db()
        assert isinstance(answer, str) or answer["ok"] is False
        assert card.is_pending
        assert (card.answer_text, card.resolved_via) == ("", "")

    def test_the_flags_a_person_s_launcher_serves_register_no_question_answer(
        self, monkeypatch: pytest.MonkeyPatch, slack: _Slack
    ) -> None:
        _set(monkeypatch, OWNER_BOX)

        served = _through_t3_mcp_serve(
            [*SHIM_FLAGS, AS_OWNER], lambda server: {tool.name for tool in async_to_sync(server.list_tools)()}
        )

        assert {"ticket_start", "task_create", "slack_read_link"} <= served
        assert not served & {"question_answer", "secret_write"}

    @pytest.mark.parametrize(("flags", "recorded"), [([], "local"), ([AS_OWNER], f"{OWNER_KEY} over stdio")])
    def test_a_repository_added_over_stdio_is_recorded_as_having_come_over_stdio(
        self, monkeypatch: pytest.MonkeyPatch, slack: _Slack, flags: list[str], recorded: str
    ) -> None:
        ticket = Ticket.objects.create(
            issue_url="https://gitlab.com/acme/tracker/-/issues/7",
            overlay="acme",
            state=Ticket.State.TESTED,
            repos=["api"],
            extra={"branch": "7-fix"},
        )
        _set(monkeypatch, OWNER_BOX)
        arguments = {"ticket": str(ticket.pk), "repos": ["charts"], "reason": "the chart pin lives there"}

        with patch("teatree.core.intake.ticket_repos.get_overlay_for_ticket", return_value=_Acme()):
            _through_t3_mcp_serve(flags, lambda server: _call(server, "ticket_add_repos", arguments))

        ticket.refresh_from_db()
        assert [entry["by"] for entry in ticket.extra["repo_expansions"]] == [recorded]
