"""`t3 teatree box probe` — what only the running worker can say about itself.

It runs inside the worker's pod, where the factory's own credentials resolve, and prints one tab-separated row
per check. A row carries a state, a name or a count, never a CLIENT library's exception text: it can quote the
request that failed, and that request carried the token. Teatree's own probe errors are built from a status
code or an exception type name, so those are quotable.
"""

import errno
import os
import socket
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, PropertyMock, patch

import httpx
import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.backends.gitlab.api import GitLabAPI
from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.backends.http_retry import CONNECT_ERRORS
from teatree.box_probe import box_probe, box_probe_loops, box_probe_schema, box_probe_secrets
from teatree.box_probe.box_probe_rows import Row, State
from teatree.config.credential_pass_key import PassKeyResolution, PassKeySource
from teatree.core.models import ConfigSetting
from teatree.core.overlay import OverlayConfig
from teatree.deploy_roles import ROLE_SETTING, Role
from teatree.forge_client.pool.pool import ForgePool
from teatree.provisioning.declared import DeclarationUnreadableError, DeclaredDependency
from teatree.seam_default import credentials
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.secret_store import pass_store
from teatree.utils.run import TimeoutExpired
from teatree.utils.secrets import SecretStoreError
from tests._factory_store_fakes import CANARY, fake_venue
from tests._git_login_kit import isolated_git, write_gitlab_reset_config, write_plain_store_config
from tests._memory_secret_store import store_holding

_TOKEN = "not-a-real-token-0123456789"


def _skill(name: str) -> DeclaredDependency:
    return DeclaredDependency(kind="skill", name=name, declared_in="apm.yml", remediation="run t3 setup")


def _loop(name: str, *, enabled: bool = True, admitted: bool = True) -> SimpleNamespace:
    return SimpleNamespace(name=name, enabled=enabled, admitted=admitted)


class TestRow:
    def test_a_detail_cannot_forge_a_field_or_a_row(self) -> None:
        assert Row("gitlab", State.OK, "a\tb\nc").render() == "gitlab\tok\ta b c"


class TestGitCredential(TestCase):
    @staticmethod
    def _venue_row(write_config: Callable[[Path], None], *, env: dict[str, str] | None = None) -> Row:
        with fake_venue() as venue, isolated_git(venue.home), patch.dict(os.environ, env or {}):
            venue.hold("gitlab/pat", CANARY)
            write_config(venue.home)
            (venue.home / ".git-credentials").write_text(f"https://oauth2:{CANARY}@gitlab.com\n", encoding="utf-8")
            return box_probe.GitCredentialProbe().row()

    @pytest.mark.real_secret_store
    def test_is_ok_when_git_can_use_the_stored_login(self) -> None:
        row = self._venue_row(write_plain_store_config)

        assert row.state is State.OK
        assert CANARY not in row.detail

    @pytest.mark.real_secret_store
    def test_is_red_when_a_pat_is_stored_but_a_helper_reset_hides_it_from_git(self) -> None:
        row = self._venue_row(write_gitlab_reset_config)

        assert row.state is State.RED
        assert row.check == "git-credential"
        assert CANARY not in row.detail

    @pytest.mark.real_secret_store
    def test_is_red_when_git_serves_a_different_login_than_the_stored_pat(self) -> None:
        with fake_venue() as venue, isolated_git(venue.home):
            venue.hold("gitlab/pat", CANARY)
            write_plain_store_config(venue.home)
            (venue.home / ".git-credentials").write_text("https://oauth2:glpat-stale@gitlab.com\n", encoding="utf-8")
            row = box_probe.GitCredentialProbe().row()

        assert row.state is State.RED
        assert "different" in row.detail
        assert CANARY not in row.detail
        assert "glpat-stale" not in row.detail

    @pytest.mark.real_secret_store
    def test_is_red_for_a_hidden_login_even_when_the_probe_itself_runs_with_a_gitlab_token(self) -> None:
        row = self._venue_row(write_gitlab_reset_config, env={"GITLAB_TOKEN": "glpat-not-a-secret"})

        assert row.state is State.RED

    def test_is_a_warning_when_no_pat_is_stored(self) -> None:
        with fake_venue() as venue, isolated_git(venue.home):
            row = box_probe.GitCredentialProbe().row()

        assert row.state is State.WARN

    @pytest.mark.real_secret_store
    def test_is_a_warning_when_git_does_not_answer(self) -> None:
        with (
            fake_venue() as venue,
            isolated_git(venue.home),
            patch.object(box_probe, "run_allowed_to_fail", side_effect=TimeoutExpired(["git"], 20)),
        ):
            venue.hold("gitlab/pat", CANARY)
            row = box_probe.GitCredentialProbe().row()

        assert row.state is State.WARN
        assert "did not answer" in row.detail

    def test_is_a_warning_when_the_store_cannot_be_read(self) -> None:
        with patch.object(pass_store, "read_pass", side_effect=SecretStoreError("a wedged agent")):
            row = box_probe.GitCredentialProbe().row()

        assert row.state is State.WARN
        assert "could not be read" in row.detail

    def test_compares_git_with_the_entry_the_venue_routes_the_gitlab_token_to(self) -> None:
        held = {"venue/gitlab-pat": CANARY, "gitlab/pat": "glpat-the-default-entry"}
        with fake_venue(mounted=False) as venue, isolated_git(venue.home), store_holding(held):
            ConfigSetting.objects.set_value("gitlab_token_pass_key", "venue/gitlab-pat", scope=FACTORY_OVERLAY)
            write_plain_store_config(venue.home)
            (venue.home / ".git-credentials").write_text(f"https://oauth2:{CANARY}@gitlab.com\n", encoding="utf-8")
            row = box_probe.GitCredentialProbe().row()

        assert row.state is State.OK

    def test_is_a_warning_and_not_a_missing_pat_when_the_route_cannot_be_read(self) -> None:
        unreadable = PassKeyResolution("gitlab_token_pass_key", "", PassKeySource.UNREADABLE)
        with patch.object(credentials.OverlayConfig, "resolve_pass_key", lambda _self, _name: unreadable):
            row = box_probe.GitCredentialProbe().row()

        assert row.state is State.WARN
        assert "could not be read" in row.detail


def _answer(status: int, body: dict[str, str]) -> httpx.Response:
    return httpx.Response(status, json=body, request=httpx.Request("GET", "https://gitlab.com/api/v4/user"))


def _gitlab_row_over_the_wire(*answers: Exception | httpx.Response) -> tuple[Row, Mock, list[float]]:
    host = GitLabCodeHost(client=GitLabAPI(token=_TOKEN, max_retries=0))
    pauses: list[float] = []
    session = Mock()
    session.get.side_effect = list(answers)
    with (
        patch.object(box_probe, "code_host_from_overlay", return_value=host),
        patch("teatree.backends.gitlab.http_client.client_for_url", return_value=session),
    ):
        return box_probe.gitlab_row(sleep=pauses.append), session.get, pauses


def _gitlab_row_with_the_socket_failing(socket_error: OSError) -> Row:
    host = GitLabCodeHost(client=GitLabAPI(token=_TOKEN, base_url="https://forge.invalid/api/v4", max_retries=0))
    pool = ForgePool(resolve=lambda _host, port: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("203.0.113.9", port))])
    with (
        patch.object(box_probe, "code_host_from_overlay", return_value=host),
        patch.object(ForgePool, "_shared", pool),
        patch.object(socket, "create_connection", side_effect=socket_error),
    ):
        return box_probe.gitlab_row(sleep=lambda _seconds: None)


def _unreachable(cause: str) -> str:
    return f"GitLab unreachable after 3 attempts 10 s apart ({cause})"


class TestGitlab:
    def test_names_the_account_the_token_authenticates_as(self) -> None:
        host = Mock()
        host.current_user.return_value = "factory-bot"
        with patch.object(box_probe, "code_host_from_overlay", return_value=host):
            assert box_probe.gitlab_row() == Row("gitlab", State.OK, "authenticated as factory-bot")

    def test_a_venue_with_no_backend_is_red(self) -> None:
        with patch.object(box_probe, "code_host_from_overlay", return_value=None):
            assert box_probe.gitlab_row().state is State.RED

    def test_a_refusal_is_red_and_never_echoes_the_error_text(self) -> None:
        host = Mock()
        host.current_user.side_effect = httpx.HTTPError(f"401 Unauthorized for token {_TOKEN}")
        with patch.object(box_probe, "code_host_from_overlay", return_value=host):
            row = box_probe.gitlab_row()

        assert row.state is State.RED
        assert "HTTPError" in row.detail
        assert _TOKEN not in row.detail

    def test_a_connect_failure_then_an_answer_is_green(self) -> None:
        row, requests, pauses = _gitlab_row_over_the_wire(
            httpx.ConnectError(f"for {_TOKEN}"), _answer(200, {"username": "factory-bot"})
        )

        assert row == Row("gitlab", State.OK, "authenticated as factory-bot")
        assert (requests.call_count, pauses) == (2, [10.0])

    @pytest.mark.parametrize("error_type", CONNECT_ERRORS)
    def test_every_connect_error_is_retried_then_red(self, error_type: type[Exception]) -> None:
        row, requests, pauses = _gitlab_row_over_the_wire(*[error_type(f"for {_TOKEN}") for _ in range(3)])

        assert row.state is State.RED
        assert _TOKEN not in row.detail
        assert (requests.call_count, pauses) == (3, [10.0, 10.0])

    def test_a_connect_failure_with_no_os_error_behind_it_names_only_its_type(self) -> None:
        row, _, _ = _gitlab_row_over_the_wire(*[httpx.PoolTimeout(f"for {_TOKEN}") for _ in range(3)])

        assert row == Row("gitlab", State.RED, _unreachable("PoolTimeout"))

    @pytest.mark.parametrize(
        ("socket_error", "named"),
        [
            (
                ConnectionRefusedError(errno.ECONNREFUSED, "refused"),
                f"ConnectError: ConnectionRefusedError errno {errno.ECONNREFUSED}",
            ),
            (TimeoutError(), "ConnectTimeout: TimeoutError"),
        ],
        ids=["refused", "timed-out"],
    )
    def test_the_os_error_behind_a_connect_failure_is_named_not_its_text(
        self, socket_error: OSError, named: str
    ) -> None:
        assert _gitlab_row_with_the_socket_failing(socket_error) == Row("gitlab", State.RED, _unreachable(named))

    def test_a_login_the_server_refuses_is_red_after_one_request_with_no_pause(self) -> None:
        row, requests, pauses = _gitlab_row_over_the_wire(_answer(401, {"message": "401 Unauthorized"}))

        assert row.state is State.RED
        assert "HTTPStatusError" in row.detail
        assert (requests.call_count, pauses) == (1, [])

    def test_a_response_phase_timeout_is_not_retried(self) -> None:
        row, requests, pauses = _gitlab_row_over_the_wire(httpx.ReadTimeout("slow"))

        assert "ReadTimeout" in row.detail
        assert (requests.call_count, pauses) == (1, [])


@contextmanager
def _chat_set_up() -> Iterator[None]:
    with patch.object(OverlayConfig, "declares_messenger", new_callable=PropertyMock, return_value=True):
        yield


class TestSlack:
    def test_a_passing_auth_test_is_ok(self) -> None:
        with _chat_set_up(), patch.object(box_probe, "check_slack", return_value=None):
            assert box_probe.slack_row().state is State.OK

    def test_a_definitive_failure_is_red_with_the_checks_own_reason(self) -> None:
        reason = "Slack connector: auth.test returned not-ok (invalid_auth)"
        with _chat_set_up(), patch.object(box_probe, "check_slack", side_effect=RuntimeError(reason)):
            assert box_probe.slack_row() == Row("slack", State.RED, reason)

    def test_a_venue_with_no_chat_set_up_is_ok_and_names_the_dashboard(self) -> None:
        with patch.object(OverlayConfig, "declares_messenger", new_callable=PropertyMock, return_value=False):
            row = box_probe.slack_row()

        assert (row.state, row.detail) == (State.OK, "no chat set up; messages are on the dashboard")


class TestNotion:
    def test_a_venue_without_the_token_warns_rather_than_going_red(self) -> None:
        with patch.object(box_probe, "notion_client_from_overlay", return_value=None):
            assert box_probe.notion_row().state is State.WARN

    def test_names_the_integration_the_token_belongs_to(self) -> None:
        client = Mock()
        client.whoami.return_value = {"object": "user", "type": "bot", "name": "Dashboard Sync"}
        with patch.object(box_probe, "notion_client_from_overlay", return_value=client):
            assert box_probe.notion_row() == Row("notion", State.OK, "authenticated as Dashboard Sync")

    def test_a_refused_token_is_red_and_never_echoes_the_error_text(self) -> None:
        client = Mock()
        client.whoami.side_effect = httpx.HTTPError(f"401 for {_TOKEN}")
        with patch.object(box_probe, "notion_client_from_overlay", return_value=client):
            row = box_probe.notion_row()

        assert row.state is State.RED
        assert _TOKEN not in row.detail


class TestSkills:
    @pytest.fixture
    def declared(self) -> Iterator[Mock]:
        skills = [_skill("ac-django"), _skill("ac-python")]
        with patch.object(box_probe, "skills_declared_in_apm_manifest", return_value=skills) as reader:
            yield reader

    def test_every_declared_skill_installed_is_ok(self, tmp_path: Path, declared: Mock) -> None:
        del declared
        with patch.object(box_probe, "unprovisioned", return_value=[]):
            assert box_probe.skills_row(home=tmp_path) == Row("skills", State.OK, "2 declared skill(s) installed")

    def test_a_missing_declared_skill_is_red_and_named(self, tmp_path: Path, declared: Mock) -> None:
        del declared
        with patch.object(box_probe, "unprovisioned", return_value=[_skill("ac-python")]):
            assert box_probe.skills_row(home=tmp_path) == Row(
                "skills", State.RED, "1 of 2 declared skill(s) not installed: ac-python"
            )

    def test_an_unreadable_manifest_is_red(self, tmp_path: Path, declared: Mock) -> None:
        declared.side_effect = DeclarationUnreadableError("apm.yml is not readable")

        assert box_probe.skills_row(home=tmp_path) == Row("skills", State.RED, "apm.yml is not readable")

    def test_a_manifest_that_declares_nothing_proves_nothing(self, tmp_path: Path, declared: Mock) -> None:
        declared.return_value = []

        assert box_probe.skills_row(home=tmp_path).state is State.RED

    def test_an_install_with_no_project_root_is_red(self, tmp_path: Path) -> None:
        with patch.object(box_probe, "project_root_for_running_code", return_value=None):
            assert box_probe.skills_row(home=tmp_path).state is State.RED


class TestSetup:
    def test_a_boot_whose_setup_completed_is_ok(self, tmp_path: Path) -> None:
        assert box_probe.setup_row(home=tmp_path).state is State.OK

    def test_the_marker_a_failed_setup_leaves_is_red_without_raw_marker_payload(self, tmp_path: Path) -> None:
        marker = tmp_path / box_probe.SETUP_FAILED_MARKER
        marker.parent.mkdir(parents=True)
        marker.write_text("2026-09-15T15:00:00Z t3 setup exited 1 xoxb-private\n", encoding="utf-8")

        row = box_probe.setup_row(home=tmp_path)

        assert row.state is State.RED
        assert "setup" in row.detail
        assert "xoxb-private" not in row.detail

    def test_precise_boot_marker_names_only_allowlisted_missing_skills(self, tmp_path: Path) -> None:
        marker = tmp_path / box_probe.SETUP_FAILED_MARKER
        marker.parent.mkdir(parents=True)
        marker.write_text("setup failed\n", encoding="utf-8")
        (marker.parent / "boot-latest").write_text(
            "status=failed\nstage=setup\ncause=missing-skills\nmissing=t3-teatree,cold-review\n",
            encoding="utf-8",
        )

        row = box_probe.setup_row(home=tmp_path)

        assert row.state is State.RED
        assert "missing-skills" in row.detail
        assert "t3-teatree,cold-review" in row.detail


class TestLoops:
    def test_preset_admitted_loop_is_not_misreported_as_off(self) -> None:
        report = SimpleNamespace(mini_loops=(_loop("dispatch", enabled=None), _loop("review", admitted=False)))
        with patch.object(box_probe_loops, "build_report", return_value=report):
            assert box_probe_loops.loops_row() == Row(
                "loops", State.OK, "1 of 2 mini-loop(s) admitted; held off: review"
            )

    def test_counts_the_loops_that_run_and_names_the_ones_held_off(self) -> None:
        report = SimpleNamespace(
            mini_loops=(_loop("tick"), _loop("inbox", admitted=False), _loop("review", enabled=False, admitted=False))
        )
        with patch.object(box_probe_loops, "build_report", return_value=report):
            assert box_probe_loops.loops_row() == Row(
                "loops", State.OK, "1 of 3 mini-loop(s) admitted; held off: inbox, review"
            )

    def test_a_box_with_no_registered_loop_is_red(self) -> None:
        with patch.object(box_probe_loops, "build_report", return_value=SimpleNamespace(mini_loops=())):
            assert box_probe_loops.loops_row().state is State.RED

    def test_every_registered_loop_held_off_warns_instead_of_reading_green(self) -> None:
        """0 of N admitted does nothing on its own, same as no loop registered — must not read OK."""
        report = SimpleNamespace(mini_loops=(_loop("tick", admitted=False), _loop("inbox", admitted=False)))
        with patch.object(box_probe_loops, "build_report", return_value=report):
            row = box_probe_loops.loops_row()
            assert row.state is State.WARN
            assert row.detail.startswith("0 of 2 mini-loop(s) admitted")
            assert row.detail.endswith("held off: tick, inbox")


class TestCliVersions:
    def test_reports_each_tool_and_warns_on_one_the_image_lacks(self, tmp_path: Path) -> None:
        bundled = tmp_path / "claude"
        versions = {"/usr/bin/claude": "2.1.268 (Claude Code)", str(bundled): "2.1.259 (Claude Code)"}

        rows = box_probe.cli_rows(
            which={"claude": "/usr/bin/claude"}.get,
            version=lambda path: versions.get(str(path)),
            bundled=bundled,
        )

        assert rows == [
            Row("cli:claude", State.OK, "2.1.268 (Claude Code)"),
            Row("cli:claude-bundled", State.OK, "2.1.259 (Claude Code)"),
            Row("cli:glab", State.WARN, "not on PATH"),
        ]

    def test_a_binary_that_does_not_answer_its_version_warns(self) -> None:
        rows = box_probe.cli_rows(which={"claude": "/usr/bin/claude"}.get, version=lambda _path: None, bundled=None)

        assert rows[0] == Row("cli:claude", State.WARN, "did not answer --version")
        assert rows[1] == Row("cli:claude-bundled", State.WARN, "no bundled CLI in this install")


class TestSecrets(TestCase):
    def test_counts_each_kind_of_mounted_login_and_never_prints_a_value(self) -> None:
        with fake_venue() as venue:
            for label in ("alice", "bob", "carol"):
                venue.mount_file(f"factory-user-claude-ada--{label}", CANARY)

            [row] = box_probe_secrets.secrets_rows()

        assert row == Row("secrets", State.OK, "mounted user secrets: 3 claude login, 0 api key")

    def test_no_mounted_login_warns(self) -> None:
        with fake_venue():
            [row] = box_probe_secrets.secrets_rows()

        assert row.state is State.WARN
        assert "no mounted AI login" in row.detail

    def test_a_role_that_mounts_no_model_login_leaves_the_count_to_the_worker(self) -> None:
        with fake_venue(), patch.dict(os.environ, {ROLE_SETTING: Role.ADMIN}):
            [row] = box_probe_secrets.secrets_rows()

        assert row == Row(
            "secrets", State.OK, "this role mounts no model login, so the worker's probe counts the logins"
        )

    def test_the_probe_reports_the_secrets_row_on_every_venue(self) -> None:
        with _every_row_ok():
            with fake_venue():
                mounted = [row for row in box_probe.collect(home=Path()) if row.check == "secrets"]
            with fake_venue(mounted=False):
                unmounted = [row for row in box_probe.collect(home=Path()) if row.check == "secrets"]

        assert [row.state for row in mounted] == [State.WARN]
        assert [row.state for row in unmounted] == [State.RED]


_EVERY_ROW_OK = {
    name: Mock(return_value=Row(name, State.OK, ""))
    for name in (
        "gitlab_row",
        "followup_repos_row",
        "slack_row",
        "notion_row",
        "model_row",
        "skills_row",
        "setup_row",
        "loops_row",
        "loop_presets_row",
        "operators_row",
        "self_improve_row",
        "push_reach_row",
    )
} | {"cli_rows": Mock(return_value=[])}


@contextmanager
def _every_row_ok() -> Iterator[None]:
    probe = patch.object(box_probe.GitCredentialProbe, "row", return_value=Row("git-credential", State.OK, ""))
    with patch.multiple(box_probe, **_EVERY_ROW_OK), probe:
        yield


class TestCollect:
    def test_asks_every_check_once_in_a_stable_order(self, tmp_path: Path) -> None:
        single = (
            "gitlab_row",
            "followup_repos_row",
            "identity_exceptions_row",
            "git_credential_row",
            "slack_row",
            "notion_row",
            "model_row",
            "skills_row",
            "setup_row",
            "loops_row",
            "loop_presets_row",
            "operators_row",
            "self_improve_row",
            "deployment_mode_row",
        )
        targets = {"git_credential_row": (box_probe.GitCredentialProbe, "row")}
        patches = [
            patch.object(*targets.get(name, (box_probe, name)), return_value=Row(name, State.OK, "")) for name in single
        ]
        patches.extend(
            [
                patch.object(box_probe_schema, "schema_row", return_value=Row("schema_row", State.OK, "")),
                patch.object(box_probe_schema, "stored_names_row", return_value=Row("stored_names_row", State.OK, "")),
                patch.object(box_probe, "work_rows", return_value=[Row("work_rows", State.OK, "")]),
                patch.object(box_probe, "cli_rows", return_value=[Row("cli_rows", State.OK, "")]),
                patch.object(box_probe, "secrets_rows", return_value=[]),
                patch.object(box_probe, "forge_writer_rows", return_value=[Row("forge_writer_rows", State.OK, "")]),
                patch.object(box_probe, "push_reach_row", return_value=Row("push_reach_row", State.OK, "")),
                patch.object(box_probe, "agent_sandbox_rows", return_value=[Row("agent_sandbox_rows", State.OK, "")]),
                patch.object(
                    box_probe, "critical_workflow_rows", return_value=[Row("critical_workflow_rows", State.OK, "")]
                ),
            ]
        )
        for started in patches:
            started.start()
        try:
            checks = [row.check for row in box_probe.collect(home=tmp_path)]
        finally:
            for started in patches:
                started.stop()

        assert checks == [
            *single[:4],
            "forge_writer_rows",
            "push_reach_row",
            "agent_sandbox_rows",
            *single[4:11],
            "schema_row",
            "stored_names_row",
            single[11],
            "critical_workflow_rows",
            *single[12:],
            "work_rows",
            "cli_rows",
        ]


def test_collect_asks_the_forge_writer_rows_without_the_planting_scan(tmp_path: Path) -> None:
    with (
        patch.object(box_probe, "forge_writer_rows", return_value=[]) as asked,
        patch.object(box_probe, "push_reach_row", return_value=Row("push-reach", State.OK, "")),
        patch.object(box_probe, "agent_sandbox_rows", return_value=[]),
        patch.object(box_probe, "identity_exceptions_row", return_value=Row("identity-exceptions", State.OK, "")),
        patch.object(box_probe, "cli_rows", return_value=[]),
        patch.object(box_probe, "secrets_rows", return_value=[]),
        patch.object(box_probe, "gitlab_row", return_value=Row("gitlab", State.OK, "")),
        patch.object(box_probe.GitCredentialProbe, "row", return_value=Row("git", State.OK, "")),
        patch.object(box_probe, "slack_row", return_value=Row("slack", State.OK, "")),
        patch.object(box_probe, "notion_row", return_value=Row("notion", State.OK, "")),
        patch.object(box_probe, "model_row", return_value=Row("model", State.OK, "")),
        patch.object(box_probe, "skills_row", return_value=Row("skills", State.OK, "")),
        patch.object(box_probe, "setup_row", return_value=Row("setup", State.OK, "")),
        patch.object(box_probe, "loops_row", return_value=Row("loops", State.OK, "")),
        patch.object(box_probe, "loop_presets_row", return_value=Row("loop-presets", State.OK, "")),
        patch.object(box_probe, "schema_rows", return_value=[Row("schema", State.OK, "")]),
        patch.object(box_probe, "operators_row", return_value=Row("operators", State.OK, "")),
        patch.object(box_probe, "critical_workflow_rows", return_value=[]),
        patch.object(box_probe, "self_improve_row", return_value=Row("self_improve", State.OK, "")),
        patch.object(box_probe, "deployment_mode_row", return_value=Row("deployment_mode", State.OK, "")),
        patch.object(box_probe, "work_rows", return_value=[]),
    ):
        box_probe.collect(home=tmp_path)

    asked.assert_called_once_with()


class TestProbeCommand:
    def test_prints_one_row_per_check(self) -> None:
        rows = [Row("gitlab", State.OK, "authenticated as factory-bot"), Row("notion", State.WARN, "no token")]
        out = StringIO()
        with patch.object(box_probe, "collect", return_value=rows):
            call_command("box", "probe", stdout=out)

        assert out.getvalue().splitlines() == ["gitlab\tok\tauthenticated as factory-bot", "notion\twarn\tno token"]

    def test_a_red_row_makes_the_probe_exit_non_zero(self) -> None:
        with (
            patch.object(box_probe, "collect", return_value=[Row("slack", State.RED, "invalid_auth")]),
            pytest.raises(SystemExit) as exited,
        ):
            call_command("box", "probe", stdout=StringIO())

        assert exited.value.code == 1
