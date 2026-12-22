"""Tests for the ``t3 mcp serve`` CLI command."""

import asyncio
import contextvars
import json
import os
import subprocess
import sys
import tempfile
from collections.abc import Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

import pytest
import typer
from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client
from pytest_django.plugin import DjangoDbBlocker
from typer.testing import CliRunner

from teatree.agents.coordinator_capabilities import ADMIN_RUN
from teatree.agents.live_delivery import MAILBOX_AUTH_ENV
from teatree.agents.live_mailbox_client import MailboxClient, MailboxError, NoLiveWorkerError
from teatree.backends.types import Service
from teatree.cli.mcp import serve
from teatree.config.control_database import URL_SETTING
from teatree.core.mcp_registration import serve_flags_for_phase
from teatree.mcp import iap, oidc, services_notion
from teatree.mcp.access import NO_CALLER, Caller, current_caller
from teatree.mcp.server import TeatreeMcpServer, build_server
from teatree.types import AskerLevel
from tests._private_database_url import private_database_url
from tests.teatree_mcp._call_tool_result import structured

runner = CliRunner()
_NO_SIGN_IN = {iap.AUDIENCE_ENV: "", oidc.ISSUER_ENV: "", oidc.AUDIENCE_ENV: "", oidc.DOMAIN_CLAIM_ENV: ""}


def _unwrapped(output: str) -> str:
    return " ".join(output.replace("│", " ").split())


_app = typer.Typer()
_app.command()(serve)


def _served_tools(flags: list[str]) -> set[str]:
    served: list[TeatreeMcpServer] = []
    with (
        patch("teatree.cli.mcp.ensure_django"),
        patch("teatree.mcp.server.get_all_overlays", return_value={}),
        patch("teatree.mcp.server._required_services", return_value=frozenset({Service.SLACK})),
        patch.object(TeatreeMcpServer, "run", autospec=True, side_effect=lambda server, _: served.append(server)),
    ):
        assert runner.invoke(_app, flags).exit_code == 0
    return {tool.name for tool in asyncio.run(served[0].list_tools())}


@pytest.mark.parametrize("tool", ["slack_delete", "slack_edit", "slack_unreact"])
class TestAChangeToWhatTheBotPutInSlackIsServedToAnAdminsCoordinatorAlone:
    def test_a_write_phases_server_does_not_serve_it(self, tool: str) -> None:
        served = _served_tools(serve_flags_for_phase("coding"))

        assert "slack_react" in served
        assert tool not in served

    def test_an_admins_coordinators_server_serves_it(self, tool: str) -> None:
        assert tool in _served_tools(list(ADMIN_RUN.mcp_serve_flags))


class TestServeCommand:
    def test_attended_server_passes_mailbox_identity_without_exporting_its_token(self) -> None:
        seen: list[tuple[dict[str, object], bool]] = []

        def build(**kwargs: object) -> object:
            seen.append((kwargs, MAILBOX_AUTH_ENV in os.environ))
            return type("Server", (), {"run": lambda self, transport: None})()

        with (
            patch.dict(os.environ),
            patch("teatree.cli.mcp.ensure_django"),
            patch("teatree.agents.live_mailbox_client.InteractiveMailboxLease.connect") as connect,
            patch("teatree.mcp.server.build_server", side_effect=build),
        ):
            os.environ.pop(MAILBOX_AUTH_ENV, None)
            connect.return_value.socket_path = Path("/tmp/worker.sock")
            connect.return_value.token = "test-token"
            connect.return_value.mcp_env.return_value = {MAILBOX_AUTH_ENV: "test-token"}
            result = runner.invoke(_app, ["--interactive"])

        assert result.exit_code == 0
        assert len(seen) == 1
        assert not seen[0][1]
        assert seen[0][0]["mailbox_client"].token == "test-token"

    def test_the_notion_write_seam_is_registered_before_the_server_is_built(self) -> None:
        factories = []
        original = services_notion._factory_registry.factory
        services_notion.register_notion_write_seam(services_notion._unregistered_factory)
        try:
            with (
                patch("teatree.cli.mcp.ensure_django"),
                patch(
                    "teatree.mcp.server.build_server",
                    side_effect=lambda **_: factories.append(services_notion._factory_registry.factory),
                ),
            ):
                runner.invoke(_app, [])
        finally:
            services_notion.register_notion_write_seam(original)

        assert len(factories) == 1
        assert factories[0] is not services_notion._unregistered_factory

    def test_bootstraps_django_then_runs_stdio_server(self) -> None:
        with (
            patch("teatree.cli.mcp.ensure_django") as ensure_mock,
            patch("teatree.mcp.server.build_server") as build_mock,
        ):
            result = runner.invoke(_app, [])

        assert result.exit_code == 0
        ensure_mock.assert_called_once_with()
        build_mock.assert_called_once_with(read_only=False, allowed_writes=frozenset())
        build_mock.return_value.run.assert_called_once_with("stdio")

    def test_the_http_transport_serves_behind_iap_with_no_local_caller(self) -> None:
        served: list[tuple[Caller, dict[str, object]]] = []
        audience = "/projects/1/global/backendServices/2"
        with (
            patch("teatree.cli.mcp.ensure_django"),
            patch.dict(os.environ, {**_NO_SIGN_IN, iap.AUDIENCE_ENV: audience}),
            patch("teatree.cli.mcp.reap_orphaned_servers") as reap_mock,
            patch("teatree.mcp.server.build_server") as build_mock,
            patch(
                "teatree.mcp.http_transport.serve_http",
                side_effect=lambda _server, verifier, **bind: served.append(
                    (current_caller(), {**bind, "audience": verifier.audience})
                ),
            ),
        ):
            result = contextvars.Context().run(runner.invoke, _app, ["--http", "10.0.0.7:8765"])

        assert result.exit_code == 0, result.output
        build_mock.assert_called_once_with(read_only=False, over_network=True)
        build_mock.return_value.run.assert_not_called()
        reap_mock.assert_not_called()
        assert served == [(NO_CALLER, {"host": "10.0.0.7", "port": 8765, "audience": audience})]

    @pytest.mark.parametrize(
        ("argv", "reason"),
        [
            (["--http", "127.0.0.1:8765"], "no sign-in mode is configured"),
            (["--http", "8765"], "HOST:PORT"),
            (["--http", "127.0.0.1:8765", "--interactive"], "stdio flags"),
            (["--http", "127.0.0.1:8765", "--colleague"], "stdio flags"),
            (["--http", "127.0.0.1:8765", "--allow-write", "pr_create"], "stdio flags"),
        ],
    )
    def test_the_http_transport_refuses_to_start_without_a_sign_in_mode_or_with_stdio_only_flags(
        self, argv: list[str], reason: str
    ) -> None:
        with (
            patch("teatree.cli.mcp.ensure_django"),
            patch.dict(os.environ, _NO_SIGN_IN),
            patch("teatree.mcp.server.build_server") as build_mock,
            patch("teatree.mcp.http_transport.serve_http") as serve_mock,
        ):
            result = runner.invoke(_app, argv)

        assert result.exit_code == 2, result.output
        assert reason in _unwrapped(result.output)
        build_mock.assert_not_called()
        serve_mock.assert_not_called()

    def test_the_http_transport_serves_behind_an_openid_connect_provider(self) -> None:
        served: list[tuple[str, str, str]] = []
        provider = {oidc.ISSUER_ENV: "https://id.example.test/realms/factory", oidc.AUDIENCE_ENV: "teatree-mcp"}
        with (
            patch("teatree.cli.mcp.ensure_django"),
            patch.dict(os.environ, {**_NO_SIGN_IN, **provider}),
            patch("teatree.mcp.server.build_server"),
            patch(
                "teatree.mcp.http_transport.serve_http",
                side_effect=lambda _server, verifier, **_: served.append(
                    (verifier.source, verifier.issuer, verifier.audience)
                ),
            ),
        ):
            result = runner.invoke(_app, ["--http", "10.0.0.7:8765"])

        assert result.exit_code == 0, result.output
        assert served == [("oidc", "https://id.example.test/realms/factory", "teatree-mcp")]

    @pytest.mark.parametrize(
        ("env", "reason"),
        [
            (
                {iap.AUDIENCE_ENV: "/projects/1/global/backendServices/2", oidc.ISSUER_ENV: "https://id.example.test"},
                "both sign-in modes are configured",
            ),
            ({oidc.ISSUER_ENV: "https://id.example.test"}, oidc.AUDIENCE_ENV),
            ({oidc.AUDIENCE_ENV: "teatree-mcp"}, oidc.ISSUER_ENV),
            ({oidc.ISSUER_ENV: "http://id.example.test", oidc.AUDIENCE_ENV: "teatree-mcp"}, "https issuer"),
        ],
    )
    def test_the_http_transport_refuses_to_start_with_both_modes_or_half_a_provider(
        self, env: dict[str, str], reason: str
    ) -> None:
        with (
            patch("teatree.cli.mcp.ensure_django"),
            patch.dict(os.environ, {**_NO_SIGN_IN, **env}),
            patch("teatree.mcp.server.build_server") as build_mock,
            patch("teatree.mcp.http_transport.serve_http") as serve_mock,
        ):
            result = runner.invoke(_app, ["--http", "127.0.0.1:8765"])

        assert result.exit_code == 2, result.output
        assert reason in _unwrapped(result.output)
        build_mock.assert_not_called()
        serve_mock.assert_not_called()

    def test_attended_server_keeps_other_tools_when_no_worker_is_online(self, caplog: pytest.LogCaptureFixture) -> None:
        with (
            patch("teatree.cli.mcp.ensure_django"),
            patch(
                "teatree.agents.live_mailbox_client.InteractiveMailboxLease.connect",
                side_effect=NoLiveWorkerError("offline"),
            ),
            patch("teatree.mcp.server.build_server") as build_mock,
        ):
            result = runner.invoke(_app, ["--interactive"])

        assert result.exit_code == 0
        assert "Attended mailbox unavailable: offline" in caplog.text
        build_mock.assert_called_once_with(read_only=False, allowed_writes=frozenset())
        build_mock.return_value.run.assert_called_once_with("stdio")

    def test_attended_server_reports_a_denied_join(self) -> None:
        with (
            patch("teatree.cli.mcp.ensure_django"),
            patch(
                "teatree.agents.live_mailbox_client.InteractiveMailboxLease.connect",
                side_effect=MailboxError("permission_denied"),
            ),
            patch("teatree.mcp.server.build_server") as build_mock,
        ):
            result = runner.invoke(_app, ["--interactive"])

        assert result.exit_code == 1
        build_mock.assert_not_called()

    def test_the_read_only_flag_reaches_the_server(self) -> None:
        with (
            patch("teatree.cli.mcp.ensure_django"),
            patch("teatree.mcp.server.build_server") as build_mock,
        ):
            result = runner.invoke(_app, ["--read-only"])

        assert result.exit_code == 0
        build_mock.assert_called_once_with(read_only=True, allowed_writes=frozenset())

    def test_a_phase_launch_reaches_the_server_whole(self) -> None:
        launch = serve_flags_for_phase("requesting_review")
        with (
            patch("teatree.cli.mcp.ensure_django"),
            patch("teatree.mcp.server.build_server") as build_mock,
        ):
            result = runner.invoke(_app, launch)

        assert result.exit_code == 0
        build_mock.assert_called_once_with(read_only=True, allowed_writes=frozenset({"review_request_post"}))

    def test_the_server_is_served_as_an_admin_or_as_the_colleague_it_was_launched_for(self) -> None:
        served: list[Caller] = []

        def build(**_: object) -> object:
            return type("Server", (), {"run": lambda self, transport: served.append(current_caller())})()

        with (
            patch("teatree.cli.mcp.ensure_django"),
            patch("teatree.mcp.server.build_server", side_effect=build),
        ):
            for flags in ([], ["--read-only", "--colleague"]):
                assert contextvars.Context().run(runner.invoke, _app, flags).exit_code == 0

        assert [caller.role for caller in served] == [AskerLevel.ADMIN, AskerLevel.COLLEAGUE]


_REPO_ROOT = Path(__file__).resolve().parents[2]
_SRC_ROOT = _REPO_ROOT / "src"
_SERVE_DRIVER = "from teatree.cli.mcp import serve; serve()"


def _attended_driver(*, interactive: bool) -> str:
    return f"from teatree.cli.mcp import serve; serve(interactive={interactive})"


_WORKER_SCRIPT = (
    "import json,sys\n"
    "from pathlib import Path\n"
    "from teatree.agents.live_mailbox import LiveMailboxBroker\n"
    "with LiveMailboxBroker(runtime_dir=Path(sys.argv[1])) as broker:\n"
    " identity=broker.register(room='ticket-1',harness='claude_sdk',label='worker-agent')\n"
    " print(json.dumps({'socket':str(identity.socket_path),'address':identity.address,"
    "'token':identity.token}),flush=True)\n"
    " sys.stdin.readline()\n"
)


def _clean_env(data_home: Path, database_url: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
    env["XDG_DATA_HOME"] = str(data_home)
    env[URL_SETTING] = database_url
    env["PYTHONPATH"] = os.pathsep.join([str(_SRC_ROOT), env.get("PYTHONPATH", "")]).rstrip(os.pathsep)
    env["DJANGO_SETTINGS_MODULE"] = "teatree.settings"
    return env


@contextmanager
def _attended_worker(database_url: str) -> Generator[tuple[Path, dict[str, str], dict[str, str], MailboxClient]]:
    with tempfile.TemporaryDirectory(prefix="t3m-", dir="/tmp") as root:
        directory = Path(root)
        env = _clean_env(directory / "xdg", database_url)
        env["T3_CONTROL_DB_DIR"] = str(directory / "control")
        worker = subprocess.Popen(
            [sys.executable, "-c", _WORKER_SCRIPT, str(directory / "control" / "live"), "t3", "worker"],
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert worker.stdout is not None
            registered = json.loads(worker.stdout.readline())
            yield directory, env, registered, MailboxClient(Path(registered["socket"]), registered["token"])
        finally:
            assert worker.stdin is not None
            worker.stdin.write("\n")
            worker.stdin.flush()
            worker.communicate(timeout=10)


async def _round_trip(env: dict[str, str]) -> tuple[set[str], dict]:
    """Drive a real MCP client against a real ``t3 mcp serve`` subprocess over stdio."""
    params = StdioServerParameters(command=sys.executable, args=["-c", _SERVE_DRIVER], env=env, cwd=str(_REPO_ROOT))
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = await session.list_tools()
        result = await session.call_tool("loop_stats", {})
        payload = json.loads(result.content[0].text)
        return {tool.name for tool in tools.tools}, payload


@pytest.fixture
def child_database_url(django_db_setup: None, django_db_blocker: DjangoDbBlocker) -> Iterator[str]:
    with django_db_blocker.unblock(), private_database_url() as url:
        yield url


@pytest.mark.integration
@pytest.mark.timeout(180)
class TestServeSubprocessSmoke:
    """End-to-end proof that an external MCP client can talk to ``t3 mcp serve``.

    Everything else in this module drives ``serve()`` in-process (mocked
    ``build_server``/``ensure_django``) or ``build_server()`` directly
    (``tests/teatree_mcp/test_server.py``) — neither exercises the actual
    stdio transport a real MCP client speaks. This spawns the CLI entry point
    as a genuine subprocess against a private control database at head and
    drives it with the official ``mcp`` client SDK.
    """

    def test_lists_tools_and_calls_one_over_real_stdio(self, tmp_path: Path, child_database_url: str) -> None:
        env = _clean_env(tmp_path / "xdg", child_database_url)

        tool_names, payload = asyncio.run(_round_trip(env))

        # Transport parity: the surface an external stdio client sees is exactly
        # the surface build_server() registers in-process (registration content
        # itself is pinned in tests/teatree_mcp/test_server.py).
        in_process = {tool.name for tool in asyncio.run(build_server().list_tools())}
        assert tool_names == in_process
        assert {"command_search", "loop_stats", "pr_create", "review_post_comment"} <= tool_names
        assert payload == {
            "overlay": "",
            "tasks": {"pending": 0, "claimed": 0, "completed": 0, "failed": 0},
            "dead_letter": 0,
        }

    def test_attended_stdio_child_joins_worker_and_exchanges_a_nonce(self, child_database_url: str) -> None:
        with _attended_worker(child_database_url) as (_directory, env, peer, agent):

            async def round_trip() -> None:
                driver = _attended_driver(interactive=True)
                params = StdioServerParameters(
                    command=sys.executable, args=["-c", driver], env=env, cwd=str(_REPO_ROOT)
                )
                async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                    await session.initialize()
                    tools = await session.list_tools()
                    names = {tool.name for tool in tools.tools}
                    assert {f"agent_mailbox_{name}" for name in ("self", "peers", "send", "inbox", "wait")} <= names
                    own = structured(await session.call_tool("agent_mailbox_self", {}))
                    outbound = asyncio.create_task(
                        session.call_tool(
                            "agent_mailbox_send",
                            {"to": peer["address"], "text": "nonce-attended", "key": "attended-1"},
                        )
                    )
                    received = await agent.wait(timeout_seconds=2)
                    assert received["messages"][0]["text"] == "nonce-attended"
                    assert structured(await outbound)["outcome"] == "accepted_inbox_read"
                    inbound = asyncio.create_task(agent.send(own["address"], "nonce-worker", "worker-1"))
                    reply = structured(await session.call_tool("agent_mailbox_wait", {"timeout_seconds": 2}))
                    assert reply["messages"][0]["text"] == "nonce-worker"
                    assert (await inbound)["outcome"] == "accepted_inbox_read"

            asyncio.run(round_trip())

    def test_interactive_flag_controls_the_stdio_mailbox_tools(self, child_database_url: str) -> None:
        with _attended_worker(child_database_url) as (_directory, env, _peer, _agent):

            async def names(*, interactive: bool) -> set[str]:
                params = StdioServerParameters(
                    command=sys.executable,
                    args=["-c", _attended_driver(interactive=interactive)],
                    env=env,
                    cwd=str(_REPO_ROOT),
                )
                async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
                    await session.initialize()
                    return {tool.name for tool in (await session.list_tools()).tools}

            without, with_flag = asyncio.run(names(interactive=False)), asyncio.run(names(interactive=True))
        mailbox = {f"agent_mailbox_{name}" for name in ("self", "peers", "send", "inbox", "wait")}
        assert mailbox.isdisjoint(without)
        assert mailbox <= with_flag
