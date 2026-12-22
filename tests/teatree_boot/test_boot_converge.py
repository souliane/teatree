"""The init role's control-database steps: what runs and in which order, what a refusal stops, what lands in the DB."""

import ast
import json
import os
import re
from collections.abc import Callable, Mapping
from io import StringIO
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import patch

import httpx
import pytest
from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.test import TestCase

from teatree.backends.github.client import GitHubCodeHost
from teatree.backends.gitlab.client import GitLabCodeHost
from teatree.boot import agent_home, boot_converge
from teatree.boot.boot_converge import (
    BUSY_PAUSES_SECONDS,
    EXIT_CODE_BY_BOOT_STAGE,
    BootConverge,
    BootStage,
    ConvergeError,
    ConvergeSettings,
    Stage,
    StepRefusedError,
    merged_slack_registry,
    named_loops,
)
from teatree.config import get_effective_settings
from teatree.config.known_settings import ALL_KNOWN_CONFIG_SETTINGS
from teatree.core.backend_factory import reset_backend_caches
from teatree.core.colleague_actions import held_action_names
from teatree.core.models import ConfigSetting, Loop, Mode
from teatree.deployment_mode import MODE_SETTING
from teatree.forge_identity.entries import PAT_ENTRY
from teatree.loops.preset_seed import default_preset_specs, seed_default_presets_and_schedules
from teatree.loops.seed import seed_default_loops_and_prompts
from teatree.ops.management.commands import boot_converge as converge_command
from teatree.ops.models import Operator
from teatree.owner_asks.owner_ask_settings import (
    COORDINATOR_WATCH_ENABLED,
    LOOP_ENABLED,
    coordinator_watch_enabled,
    loop_enabled,
)
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.secret_store.secret_registry import DEPLOYED_SLACK_REF, GITHUB_BOT
from tests._db_failure import LOCK_TIMEOUT, LOCK_TIMEOUT_MESSAGE, UNDEFINED_TABLE, database_failure
from tests._memory_secret_store import store_holding
from tests._scoped_sleep import sleep_recorded

if TYPE_CHECKING:
    from teatree.backends.gitlab.api import GitLabAPI

TOKEN_REF = "host-factory/slack"
OVERLAY = "t3-teatree"
WIRING = {"messaging_backend": "slack", "slack_token_ref": TOKEN_REF}
FLEET = ("inbox", "review", "directive_loop")
ONCE_HELD_OFF_BY_DEFAULT = ("inbox", "directive_loop")
OPERATOR_REASON = "maintenance pending investigation"
STEP_LINE = re.compile(
    r"^factory-init: step=(?P<name>[a-z-]+) seconds=\d+\.\d status=(ok|warn|fail|skip) reason=\S+$", re.MULTILINE
)
SLACK_BOT_HELD = f"factory_secrets has {TOKEN_REF}-bot"
LOOP_LIST = "loop_list"
RICH_REGISTRY = {
    OVERLAY: {
        "workspace_repos": {"example-factory": {"path": "/src", "enabled": True}},
        "custom": {"note": "keep [source: db, global] and O'Brien", "optional": None},
    },
    "t3-other": {"workspace_repos": {"other": {"path": "/other"}}},
}


class Commands:
    """`call_command` observed: every call is recorded, a named one is refused or answered, the rest run or pass."""

    def __init__(
        self,
        *,
        refuse: Mapping[str, int] | None = None,
        answer: Mapping[str, str] | None = None,
        run_the_rest: bool = False,
    ) -> None:
        self.refuse = dict(refuse or {})
        self.answer = dict(answer or {})
        self.calls: list[str] = []
        self._real = call_command if run_the_rest else None

    def __call__(self, name: str, *arguments: str, **options: object) -> None:
        key = " ".join([name, *arguments])
        self.calls.append(key)
        if key in self.refuse:
            raise SystemExit(self.refuse[key])
        if key in self.answer:
            options["stdout"].write(self.answer[key])  # type: ignore[union-attr]
        elif self._real is not None:
            self._real(name, *arguments, **options)


def converge_with(
    *,
    preset_loops_off: str = "",
    disabled_loops: str = ",".join(ONCE_HELD_OFF_BY_DEFAULT),
    first_admin: tuple[str, str] = ("", ""),
) -> tuple[BootConverge, StringIO, StringIO]:
    out, err = StringIO(), StringIO()
    settings = ConvergeSettings(
        overlay_name=OVERLAY,
        slack_token_ref=TOKEN_REF,
        preset_loops_off=preset_loops_off,
        disabled_loops=disabled_loops,
        first_admin=first_admin,
    )
    return BootConverge(settings, out=out, err=err), out, err


def loop_listing(*names: str, held_off: tuple[str, ...] = ()) -> str:
    return json.dumps(
        {"mini_loops": [{"name": name, "enabled": False if name in held_off else None} for name in names]}
    )


def settle_commands(*, held_off: tuple[str, ...] = (), refuse: Mapping[str, int] | None = None) -> Commands:
    return Commands(
        refuse={SLACK_BOT_HELD: 1, **(refuse or {})},
        answer={LOOP_LIST: loop_listing(*FLEET, "dream", held_off=held_off)},
    )


@pytest.fixture(autouse=True)
def no_slack_dm_channels(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    opened: list[str] = []
    monkeypatch.setattr(agent_home, "open_slack_dm_channels", lambda _echo: opened.append("dm"))
    return opened


@pytest.mark.django_db
class TestPrepare:
    def test_it_migrates_and_creates_no_key(self) -> None:
        commands = Commands()
        converge, out, _err = converge_with()

        with patch.object(boot_converge, "call_command", commands):
            converge.run([Stage.PREPARE])

        assert commands.calls == ["db migrate"]
        assert [match["name"] for match in STEP_LINE.finditer(out.getvalue())] == [
            "migrate",
            "merge-pool",
            "converge-prepare",
        ]

    def test_a_refused_migration_stops_init_at_the_db_stage(self) -> None:
        commands = Commands(refuse={"db migrate": 1})
        converge, _out, _err = converge_with()

        with patch.object(boot_converge, "call_command", commands), pytest.raises(ConvergeError) as refusal:
            converge.run([Stage.PREPARE])

        assert refusal.value.stage is BootStage.DB
        assert commands.calls == ["db migrate"]


class TestTheFirstAdminStep(TestCase):
    def setUp(self) -> None:
        Operator.objects.all().delete()

    def test_the_variable_read_at_boot_registers_the_first_admin_after_the_migration_with_no_terminal(self) -> None:
        settings = ConvergeSettings.from_environment(
            {"FACTORY_BOOTSTRAP_ADMIN": "ada", "FACTORY_BOOTSTRAP_ADMIN_SLACK_ID": "U0ADA"},
            overlay_name=OVERLAY,
            slack_token_ref=TOKEN_REF,
        )
        converge, out, _err = converge_with(first_admin=settings.first_admin)

        with (
            patch.object(boot_converge, "call_command", Commands()),
            patch("teatree.ops.management.commands.bootstrap_admin.direct_owner_action", return_value=False),
        ):
            converge.run([Stage.PREPARE])

        assert list(Operator.objects.values_list("gitlab_handle", "slack_id", "role")) == [("ada", "U0ADA", "admin")]
        steps = [match["name"] for match in STEP_LINE.finditer(out.getvalue())]
        assert steps == ["migrate", "first-admin", "merge-pool", "converge-prepare"]

    def test_every_boot_gives_an_only_active_admin_the_merge_pool_with_no_variable_set(self) -> None:
        Operator.objects.create(gitlab_handle="ada", slack_id="U0ADA", role="admin")
        converge, out, _err = converge_with()

        with patch.object(boot_converge, "call_command", Commands()):
            converge.run([Stage.PREPARE])

        assert Operator.objects.merge_account_handle() == "ada"
        assert "ada is the only active admin and now holds the merge pool" in out.getvalue()
        assert [match["name"] for match in STEP_LINE.finditer(out.getvalue())] == [
            "migrate",
            "merge-pool",
            "converge-prepare",
        ]

    def test_boot_moves_the_merge_pool_from_a_deactivated_admin_to_the_only_active_one(self) -> None:
        Operator.objects.create(gitlab_handle="ada", slack_id="U0ADA", role="admin")
        Operator.objects.create(
            gitlab_handle="bob", slack_id="U0BOB", role="admin", active=False, holds_merge_pool=True
        )
        converge, out, _err = converge_with()

        with patch.object(boot_converge, "call_command", Commands()):
            converge.run([Stage.PREPARE])

        assert list(Operator.objects.filter(holds_merge_pool=True).values_list("gitlab_handle", flat=True)) == ["ada"]
        assert "taken from bob" in out.getvalue()

    def test_a_refused_first_admin_is_a_warning_and_init_goes_on(self) -> None:
        Operator.objects.create(gitlab_handle="bob", slack_id="U0BOB", role="admin")
        converge, out, err = converge_with(first_admin=("ada", ""))

        with patch.object(boot_converge, "call_command", Commands()):
            converge.run([Stage.PREPARE])

        assert "already has an admin" in err.getvalue()
        assert "step=first-admin" in out.getvalue()
        assert "status=warn" in out.getvalue()
        assert list(Operator.objects.values_list("gitlab_handle", flat=True)) == ["bob"]


class TestSecrets:
    def test_it_logs_the_forge_in_then_learns_the_projects_and_touches_no_stored_secret(self) -> None:
        commands = Commands()
        converge, _out, _err = converge_with()

        with patch.object(boot_converge, "call_command", commands):
            converge.run([Stage.SECRETS])

        assert commands.calls == ["factory_secrets forge-auth", "factory_secrets learn-projects"]

    def test_a_refused_project_lookup_warns_and_the_forge_login_still_ran(self) -> None:
        commands = Commands(refuse={"factory_secrets learn-projects": 1})
        converge, _out, err = converge_with()

        with patch.object(boot_converge, "call_command", commands):
            converge.run([Stage.SECRETS])

        assert "WARN could not learn the numeric ids" in err.getvalue()
        assert commands.calls == ["factory_secrets forge-auth", "factory_secrets learn-projects"]

    def test_a_refused_forge_login_stops_init_at_the_secrets_stage_before_projects_are_learned(self) -> None:
        commands = Commands(refuse={"factory_secrets forge-auth": 1})
        converge, _out, _err = converge_with()

        with patch.object(boot_converge, "call_command", commands), pytest.raises(ConvergeError) as refusal:
            converge.run([Stage.SECRETS])

        assert refusal.value.stage is BootStage.SECRETS
        assert "factory_secrets learn-projects" not in commands.calls

    def test_a_step_that_crashes_is_a_warning_when_init_can_go_on_and_a_stop_when_it_cannot(self) -> None:
        converge, _out, err = converge_with()

        def crash_in(name: str) -> Callable[..., None]:
            def call(command: str, *arguments: str, **_options: object) -> None:
                if " ".join([command, *arguments]) == name:
                    message = "boom"
                    raise RuntimeError(message)

            return call

        with patch.object(boot_converge, "call_command", crash_in("factory_secrets learn-projects")):
            converge.run([Stage.SECRETS])
        assert "WARN step=learn-projects crashed" in err.getvalue()

        with (
            patch.object(boot_converge, "call_command", crash_in("factory_secrets forge-auth")),
            pytest.raises(ConvergeError) as refusal,
        ):
            converge.run([Stage.SECRETS])
        assert refusal.value.stage is BootStage.SECRETS


class TestSettle:
    def test_the_shipped_loops_are_seeded_first_and_the_fleet_split_comes_last(self) -> None:
        commands = settle_commands()
        converge, _out, _err = converge_with()

        with patch.object(boot_converge, "call_command", commands):
            converge.run([Stage.SETTLE])

        assert commands.calls[0] == "seed_loops"
        assert commands.calls[-2:] == [f"loop_state override {loop} off" for loop in ONCE_HELD_OFF_BY_DEFAULT]
        assert "config_setting set worker_quiescing false" in commands.calls
        assert not [call for call in commands.calls if call.startswith("loop_preset edit")]

    def test_a_failed_loop_seed_stops_init_at_the_seed_stage_and_nothing_after_it_runs(self) -> None:
        commands = settle_commands(refuse={"seed_loops": 1})
        converge, _out, err = converge_with()

        with patch.object(boot_converge, "call_command", commands), pytest.raises(ConvergeError) as refusal:
            converge.run([Stage.SETTLE])

        assert refusal.value.stage is BootStage.SEED
        assert commands.calls == ["seed_loops"]
        assert "seed-loops' failed" in err.getvalue()

    def test_a_refused_seed_is_named_on_stderr_and_every_step_after_it_still_runs(self) -> None:
        commands = settle_commands(refuse={"config_setting set provision_max_concurrency 1": 2})
        converge, out, err = converge_with()

        with patch.object(boot_converge, "call_command", commands):
            converge.run([Stage.SETTLE])

        warnings = [line for line in err.getvalue().splitlines() if line.startswith("factory-init: WARNING")]
        assert any("provision_max_concurrency" in line for line in warnings)
        assert "config_setting set worker_quiescing false" in commands.calls
        assert "loop_state override inbox off" in commands.calls
        assert "factory-init: step=fleet-split" in out.getvalue()

    def test_an_operator_override_is_preserved_and_not_written_again(self) -> None:
        commands = settle_commands()
        commands.answer["config_setting get agent_harness"] = "  agent_harness = 'claude_sdk'  [source: db, global]\n"
        converge, out, _err = converge_with()

        with patch.object(boot_converge, "call_command", commands):
            converge.run([Stage.SETTLE])

        assert "factory-init: agent_harness already set (operator override preserved) - skipping" in out.getvalue()
        assert 'config_setting set agent_harness "claude_sdk"' not in commands.calls
        assert "config_setting set provision_max_concurrency 1" in commands.calls

    def test_a_worker_quiescing_that_cannot_be_cleared_warns_and_init_goes_on(self) -> None:
        commands = settle_commands(refuse={"config_setting set worker_quiescing false": 1})
        converge, _out, err = converge_with()

        with patch.object(boot_converge, "call_command", commands):
            converge.run([Stage.SETTLE])

        assert "WARNING could not clear worker_quiescing" in err.getvalue()
        assert "loop_state override inbox off" in commands.calls

    def test_a_fleet_split_that_cannot_list_the_loops_stops_init_at_the_config_stage(self) -> None:
        commands = Commands(refuse={SLACK_BOT_HELD: 1}, answer={LOOP_LIST: loop_listing()})
        converge, _out, err = converge_with()

        with patch.object(boot_converge, "call_command", commands), pytest.raises(ConvergeError) as refusal:
            converge.run([Stage.SETTLE])

        assert refusal.value.stage is BootStage.CONFIG
        assert "seed-loops" in err.getvalue().split("could not read the registered loops", 1)[1]

    def test_an_unknown_loop_in_the_override_stops_init_naming_it_and_the_valid_ones(self) -> None:
        commands = settle_commands()
        converge, _out, err = converge_with(disabled_loops="inbox, retired_loop")

        with patch.object(boot_converge, "call_command", commands), pytest.raises(ConvergeError) as refusal:
            converge.run([Stage.SETTLE])

        assert refusal.value.stage is BootStage.CONFIG
        assert "names an unknown loop 'retired_loop'" in err.getvalue()
        assert "inbox review directive_loop dream" in err.getvalue()
        assert not any(call.startswith("loop_state") for call in commands.calls)

    def test_a_loop_teatree_no_longer_ships_is_skipped_with_a_line_and_init_goes_on(self) -> None:
        commands = settle_commands()
        converge, out, _err = converge_with(disabled_loops="inbox, devops_thread")

        with patch.object(boot_converge, "call_command", commands):
            converge.run([Stage.SETTLE])

        assert "FACTORY_DISABLED_LOOPS names devops_thread, which teatree no longer ships; skipped" in out.getvalue()
        assert "loop_state override inbox off" in " ".join(commands.calls)
        assert "devops_thread" not in " ".join(commands.calls)

    def test_a_refused_force_off_stops_init_at_the_config_stage(self) -> None:
        commands = settle_commands(refuse={"loop_state override inbox off": 2})
        converge, _out, err = converge_with(disabled_loops=",".join(FLEET))

        with patch.object(boot_converge, "call_command", commands), pytest.raises(ConvergeError) as refusal:
            converge.run([Stage.SETTLE])

        assert refusal.value.stage is BootStage.CONFIG
        assert "'t3 loop override inbox off' FAILED" in err.getvalue()


class TestExitCodes:
    @pytest.mark.django_db
    @pytest.mark.parametrize(
        ("refused", "stage"),
        [
            ("db migrate", BootStage.DB),
            ("factory_secrets forge-auth", BootStage.SECRETS),
            ("seed_loops", BootStage.SEED),
        ],
    )
    def test_the_command_exits_with_the_code_the_entrypoint_maps_to_the_boot_stage(
        self, refused: str, stage: BootStage
    ) -> None:
        commands = Commands(refuse={refused: 1}, answer={LOOP_LIST: loop_listing(*FLEET)})
        stages = {"seed_loops": ["settle"], "factory_secrets forge-auth": ["secrets"]}.get(refused, ["prepare"])

        with (
            patch.object(boot_converge, "call_command", commands),
            pytest.raises(SystemExit) as exited,
        ):
            call_command("boot_converge", *stages, "--overlay-name", OVERLAY, "--slack-token-ref", TOKEN_REF)

        assert exited.value.code == EXIT_CODE_BY_BOOT_STAGE[stage]

    def test_every_boot_stage_the_marker_allows_has_its_own_code(self) -> None:
        assert sorted(EXIT_CODE_BY_BOOT_STAGE.values()) == [71, 72, 73, 74, 75]

    def test_the_entrypoint_names_no_overlay_and_no_slack_prefix_the_command_defaults_to_the_built_in_ones(
        self,
    ) -> None:
        seen: list[ConvergeSettings] = []

        class Recording:
            def __init__(self, settings: ConvergeSettings, **_streams: object) -> None:
                seen.append(settings)

            def run(self, _stages: object) -> None:
                return None

        with patch.object(converge_command, "BootConverge", Recording):
            call_command("boot_converge", "model-lane")

        assert [(settings.overlay_name, settings.slack_token_ref) for settings in seen] == [
            (FACTORY_OVERLAY, DEPLOYED_SLACK_REF)
        ]


@pytest.mark.django_db
class TestBusyDatabase:
    @pytest.mark.parametrize(
        ("pgcode", "message"),
        [
            pytest.param(LOCK_TIMEOUT, LOCK_TIMEOUT_MESSAGE, id="locked"),
            pytest.param(
                None, 'connection to server at "db" (10.0.0.2), port 5432 failed: Connection refused', id="unreachable"
            ),
        ],
    )
    def test_a_busy_or_unreachable_database_is_retried_on_the_entrypoint_s_backoff_schedule(
        self, pgcode: str | None, message: str
    ) -> None:
        attempts = {"count": 0}

        def busy_twice(command: str, *_arguments: str, **_options: object) -> None:
            attempts["count"] += 1
            if attempts["count"] <= 2:
                raise database_failure(pgcode, message)

        converge, _out, err = converge_with()
        naps: list[float] = []

        with (
            patch.object(boot_converge, "call_command", busy_twice),
            sleep_recorded(side_effect=naps.append),
            patch.object(boot_converge, "connections"),
        ):
            converge.run([Stage.PREPARE])

        assert naps == list(BUSY_PAUSES_SECONDS[:2])
        assert err.getvalue().count("the control database is busy or unreachable") == 2

    def test_a_database_that_stays_locked_stops_init_after_the_last_pause(self) -> None:
        def always_locked(command: str, *_arguments: str, **_options: object) -> None:
            raise database_failure()

        converge, _out, _err = converge_with()
        naps: list[float] = []

        with (
            patch.object(boot_converge, "call_command", always_locked),
            sleep_recorded(side_effect=naps.append),
            patch.object(boot_converge, "connections"),
            pytest.raises(ConvergeError) as refusal,
        ):
            converge.run([Stage.PREPARE])

        assert refusal.value.stage is BootStage.DB
        assert naps == list(BUSY_PAUSES_SECONDS)

    def test_any_other_database_error_is_not_retried(self) -> None:
        calls: list[str] = []

        def broken(command: str, *_arguments: str, **_options: object) -> None:
            calls.append(command)
            raise database_failure(UNDEFINED_TABLE, 'relation "teatree_core_loop" does not exist')

        converge, _out, _err = converge_with()

        with (
            patch.object(boot_converge, "call_command", broken),
            sleep_recorded() as nap,
            pytest.raises(ConvergeError),
        ):
            converge.run([Stage.PREPARE])

        assert calls == ["db"]
        nap.assert_not_called()


_BOT_ADDRESS = "service_account_group_1_abc@noreply.gitlab.example"
_BOT_ACCOUNT: dict[str, object] = {
    "username": "service_account_group_1_abc",
    "name": "Factory Bot",
    "email": "primary@noreply.gitlab.example",
    "commit_email": _BOT_ADDRESS,
}


def _stored_identity() -> object:
    return ConfigSetting.objects.get_effective("factory_commit_identity")


class TestTheCommitIdentityIsReadFromTheStore(TestCase):
    def setUp(self) -> None:
        Operator.objects.create(gitlab_handle="the-owner", role="admin", slack_id="U0OWNER", holds_merge_pool=True)

    @staticmethod
    def _run(*, held: bool = True, account: object = None, host: object = None) -> tuple[int, str, list[str]]:
        asked: list[str] = []

        def forge(endpoint: str) -> object:
            asked.append(endpoint)
            if isinstance(account, Exception):
                raise account
            return _BOT_ACCOUNT if account is None else account

        gitlab = GitLabCodeHost(client=cast("GitLabAPI", SimpleNamespace(get_json=forge)))
        configured = (host or gitlab) if held else None
        out, err = StringIO(), StringIO()
        with patch("teatree.boot.commit_identity_boot.code_host_from_overlay", return_value=configured):
            try:
                call_command(
                    "boot_converge",
                    "identity",
                    "--overlay-name",
                    OVERLAY,
                    "--slack-token-ref",
                    TOKEN_REF,
                    stdout=out,
                    stderr=err,
                )
            except SystemExit as exited:
                return int(exited.code or 0), out.getvalue() + err.getvalue(), asked
        return 0, out.getvalue() + err.getvalue(), asked

    def test_an_empty_setting_is_filled_once_from_the_bot_account_s_commit_address_and_logged(self) -> None:
        code, log, asked = self._run()

        assert (code, asked) == (0, ["user"])
        assert _stored_identity() == f"Factory Bot <{_BOT_ADDRESS}>"
        assert f"factory_commit_identity filled from the factory's forge account: Factory Bot <{_BOT_ADDRESS}>" in log
        assert self._run()[2] == []

    def test_an_account_with_no_commit_address_gives_its_primary_one(self) -> None:
        self._run(account={**_BOT_ACCOUNT, "commit_email": ""})

        assert _stored_identity() == "Factory Bot <primary@noreply.gitlab.example>"

    def test_a_github_instance_is_filled_with_its_account_s_no_reply_address(self) -> None:
        user = {"login": "factory-bot", "id": 42, "name": None, "email": "mailbox@example.org"}

        with patch("teatree.backends.github.client.api_get", return_value=user):
            code, log, _asked = self._run(host=GitHubCodeHost(token="bot-login"))

        assert code == 0, log
        assert _stored_identity() == "factory-bot <42+factory-bot@users.noreply.github.com>"

    def test_a_stored_identity_wins_and_the_account_is_never_asked(self) -> None:
        ConfigSetting.objects.set_value("factory_commit_identity", "Stored Bot <stored@noreply.gitlab.example>")

        code, _log, asked = self._run()

        assert (code, asked) == (0, [])
        assert _stored_identity() == "Stored Bot <stored@noreply.gitlab.example>"

    def test_with_neither_source_it_says_so_naming_both_and_stores_nothing(self) -> None:
        cases: dict[str, dict[str, object]] = {
            "no token stored": {"held": False},
            "the forge does not answer": {"account": httpx.ConnectError("unreachable")},
            "the account shows no address": {"account": {**_BOT_ACCOUNT, "commit_email": "", "email": ""}},
        }
        for case, arranged in cases.items():
            with self.subTest(case=case):
                code, log, _asked = self._run(**arranged)

                assert code == 0, log
                assert "factory_commit_identity setting is empty" in log
                assert "the factory's forge account gave none" in log
                assert _stored_identity() is None

    def _merge_account(self, handle: str, email: str) -> None:
        Operator.objects.all().delete()
        user = get_user_model().objects.create(username=handle, email=email)
        Operator.objects.create(
            gitlab_handle=handle, role="admin", slack_id="U0OWNER", holds_merge_pool=True, user=user
        )

    def test_a_company_instance_with_no_merge_account_holder_refuses_naming_it_and_the_command_that_sets_it(
        self,
    ) -> None:
        Operator.objects.update(holds_merge_pool=False)

        code, log, asked = self._run()

        assert code == EXIT_CODE_BY_BOOT_STAGE[BootStage.CONFIG], log
        assert "no admin holds the merge pool" in log
        assert "t3 teatree operator_role <admin-handle> admin --by <admin-handle> --merge-pool" in log
        assert (asked, _stored_identity()) == ([], None)

    def test_a_personal_instance_needs_no_merge_account_holder(self) -> None:
        Operator.objects.update(holds_merge_pool=False)

        with patch.dict(os.environ, {MODE_SETTING: "personal"}):
            code, log, _asked = self._run()

        assert code == 0, log
        assert _stored_identity() == f"Factory Bot <{_BOT_ADDRESS}>"

    def test_the_merge_account_is_never_filled_in_as_the_commit_identity(self) -> None:
        self._merge_account("the-owner", "the-owner@example.org")

        code, log, _asked = self._run(account={**_BOT_ACCOUNT, "username": "The-Owner"})

        assert code == EXIT_CODE_BY_BOOT_STAGE[BootStage.CONFIG]
        assert "the merge pool account the-owner" in log
        assert _stored_identity() is None

    def test_a_personal_instance_commits_as_its_person_who_also_holds_the_merge_pool(self) -> None:
        self._merge_account("the-owner", "the-owner@example.org")

        with patch.dict(os.environ, {MODE_SETTING: "personal"}):
            code, log, _asked = self._run(account={**_BOT_ACCOUNT, "username": "the-owner"})

        assert code == 0, log
        assert _stored_identity() == f"Factory Bot <{_BOT_ADDRESS}>"

    def test_a_stored_no_reply_address_of_the_merge_account_is_refused(self) -> None:
        self._merge_account("the-owner", "the-owner@example.org")
        ConfigSetting.objects.set_value("factory_commit_identity", "Some Name <42+the-owner@users.noreply.github.com>")

        code, log, _asked = self._run()

        assert code != 0, log
        assert "merge pool account" in log

    def test_a_personal_instance_holding_only_its_person_s_forge_token_is_filled_from_it(self) -> None:
        person = {"login": "ada", "id": 7, "name": "Ada Byron", "email": "ada@example.org"}
        for entry, read, declared in (
            (GITHUB_BOT.label, "teatree.backends.github.client.api_get", "Ada Byron <7+ada@users.noreply.github.com>"),
            (PAT_ENTRY, "teatree.backends.gitlab.api.GitLabAPI.get_json", "Ada Byron <ada@example.org>"),
        ):
            with self.subTest(entry=entry):
                ConfigSetting.objects.filter(key="factory_commit_identity").delete()
                reset_backend_caches()
                converge, _out, err = converge_with()

                with (
                    patch.dict(os.environ, {MODE_SETTING: "personal"}),
                    store_holding({entry: "their-own-token"}),
                    patch(read, return_value=person),
                ):
                    converge.run([Stage.IDENTITY])

                assert _stored_identity() == declared, err.getvalue()

    def test_a_stored_identity_that_is_the_merge_account_s_is_refused(self) -> None:
        self._merge_account("the-owner", "owner.person@example.org")
        for declared in ("Some Name <owner.person@example.org>", "Some Name <12-the-owner@users.noreply.gitlab.com>"):
            with self.subTest(declared=declared):
                ConfigSetting.objects.set_value("factory_commit_identity", declared)

                code, log, _asked = self._run()

                assert code == EXIT_CODE_BY_BOOT_STAGE[BootStage.CONFIG], log
                assert "the merge pool account the-owner" in log

    def test_init_settles_it_and_a_refusal_there_does_not_stop_the_admin_from_starting(self) -> None:
        self._merge_account("the-owner", "owner.person@example.org")
        ConfigSetting.objects.set_value("factory_commit_identity", "Some Name <owner.person@example.org>")
        converge, out, err = converge_with()

        with patch.object(boot_converge, "call_command", settle_commands()):
            converge.run([Stage.SETTLE])

        assert "step=commit-identity" in out.getvalue()
        assert "the merge pool account the-owner" in err.getvalue()


class TestStepTiming:
    def test_every_step_and_every_stage_prints_one_greppable_line(self) -> None:
        commands = settle_commands()
        converge, out, _err = converge_with()

        with patch.object(boot_converge, "call_command", commands):
            converge.run([Stage.SETTLE])

        assert [match["name"] for match in STEP_LINE.finditer(out.getvalue())] == [
            "seed-loops",
            "seed-settings",
            "quiescing",
            "slack-wiring",
            "slack-dm-channels",
            "owner-asks-on",
            "loop-presets",
            "commit-identity",
            "self-forge-identities",
            "fleet-split",
            "converge-settle",
        ]

    @pytest.mark.django_db
    def test_a_step_that_stops_init_still_prints_its_seconds(self) -> None:
        commands = Commands(refuse={"db migrate": 1})
        converge, out, _err = converge_with()

        with patch.object(boot_converge, "call_command", commands), pytest.raises(ConvergeError):
            converge.run([Stage.PREPARE])

        assert [match["name"] for match in STEP_LINE.finditer(out.getvalue())] == [
            "migrate",
            "converge-prepare",
        ]


class TestSeededSettings(TestCase):
    def test_every_key_init_writes_is_still_a_live_setting_in_the_vendored_core(self) -> None:
        written = {key for key, _value in boot_converge.SEEDED_SETTINGS} | {boot_converge.QUIESCING_KEY}
        assert written >= {"agent_harness", "worker_quiescing"}, "the check below would pass vacuously"
        assert sorted(key for key in written if key not in ALL_KNOWN_CONFIG_SETTINGS) == []

    def test_a_seed_the_operator_has_not_overridden_is_written_and_one_they_have_is_left_alone(self) -> None:
        ConfigSetting.objects.set_value("provision_max_concurrency", 4)
        converge, out, _err = converge_with()

        converge._seed_settings()

        assert ConfigSetting.objects.get_effective("agent_harness") == "claude_sdk"
        assert ConfigSetting.objects.get_effective("provision_max_concurrency") == 4
        assert "provision_max_concurrency already set (operator override preserved)" in out.getvalue()

    def test_a_stored_row_for_a_removed_cap_does_not_stop_the_seeding(self) -> None:
        ConfigSetting.objects.set_value("max_concurrent_local_stacks", 1)
        ConfigSetting.objects.set_value("overlays", {"t3-teatree": {"headless_agent_max_live": 1}})
        converge, _out, _err = converge_with()

        converge._seed_settings()

        assert ConfigSetting.objects.get_effective("agent_harness") == "claude_sdk"
        assert not hasattr(get_effective_settings(), "max_concurrent_local_stacks")

    def test_a_second_run_changes_nothing(self) -> None:
        converge, out, _err = converge_with()
        converge._seed_settings()
        before = dict(ConfigSetting.objects.values_list("key", "written_by"))

        converge._seed_settings()

        assert dict(ConfigSetting.objects.values_list("key", "written_by")) == before
        assert out.getvalue().count("operator override preserved") == len(boot_converge.SEEDED_SETTINGS)


class TestFleetSplit(TestCase):
    def setUp(self) -> None:
        seed_default_loops_and_prompts()
        seed_default_presets_and_schedules()

    @staticmethod
    def split(disabled_loops: str = ",".join(ONCE_HELD_OFF_BY_DEFAULT)) -> tuple[BootConverge, StringIO]:
        converge, out, _err = converge_with(disabled_loops=disabled_loops)
        converge._split_fleet()
        return converge, out

    @staticmethod
    def split_with_the_shipped_default() -> None:
        settings = ConvergeSettings.from_environment({}, overlay_name=OVERLAY, slack_token_ref=TOKEN_REF)
        BootConverge(settings, out=StringIO(), err=StringIO())._split_fleet()

    @staticmethod
    def review_override() -> tuple[bool | None, str, object]:
        review = Loop.objects.get(name="review")
        return review.enabled, review.override_reason, review.override_set_at

    @classmethod
    def hold_review_off_by_hand(cls) -> tuple[bool | None, str, object]:
        Loop.objects.set_manual_override("review", runs=False, reason=OPERATOR_REASON)
        return cls.review_override()

    def test_every_named_loop_is_held_off_with_a_reason_that_names_the_setting(self) -> None:
        self.split()

        for name in ONCE_HELD_OFF_BY_DEFAULT:
            loop = Loop.objects.get(name=name)
            assert loop.enabled is False
            assert "FACTORY_DISABLED_LOOPS" in loop.override_reason

    def test_the_shipped_default_overrides_no_loop(self) -> None:
        self.split_with_the_shipped_default()

        assert not Loop.objects.exclude(enabled=None).exists()
        assert not Loop.objects.exclude(override_reason="").exists()

    def test_a_personal_instance_holds_off_the_agent_runs_nobody_asked_for_until_it_names_its_own_list(self) -> None:
        def held_off(**named: str) -> set[str]:
            Loop.objects.update(enabled=None, override_reason="")
            settings = ConvergeSettings.from_environment(
                {MODE_SETTING: "personal", **named}, overlay_name=OVERLAY, slack_token_ref=TOKEN_REF
            )
            BootConverge(settings, out=StringIO(), err=StringIO())._split_fleet()
            return set(Loop.objects.filter(enabled=False).values_list("name", flat=True))

        shipped = held_off()
        assert {"evals", "news", "arch_review", "docs_refresh", "dogfood"} <= shipped
        assert not shipped & {"inbox", "dispatch", "tickets", "review", "ship", "followup", "db_backup"}
        assert held_off(FACTORY_DISABLED_LOOPS="news") == {"news"}
        assert held_off(FACTORY_DISABLED_LOOPS="none") == set()

    def test_a_box_still_carrying_an_old_default_force_off_converges_to_every_loop_running(self) -> None:
        self.split(",".join(FLEET))
        assert [Loop.objects.get(name=name).enabled for name in FLEET] == [False, False, False]

        self.split_with_the_shipped_default()

        assert set(Loop.objects.filter(name__in=FLEET).values_list("enabled", "override_reason")) == {(None, "")}

    def test_a_deliberate_off_override_of_a_once_held_off_loop_survives_the_shipped_default(self) -> None:
        for name in ONCE_HELD_OFF_BY_DEFAULT:
            Loop.objects.set_manual_override(name, runs=False, reason=OPERATOR_REASON)

        self.split_with_the_shipped_default()

        assert set(
            Loop.objects.filter(name__in=ONCE_HELD_OFF_BY_DEFAULT).values_list("enabled", "override_reason")
        ) == {(False, OPERATOR_REASON)}

    def test_a_box_still_carrying_the_old_default_force_off_converges_under_an_explicit_value_too(self) -> None:
        self.split(",".join(FLEET))

        self.split("inbox")

        assert self.review_override() == (None, "", None)
        assert [Loop.objects.get(name=name).enabled for name in ("inbox", "directive_loop")] == [False, None]

    def test_a_deliberate_review_off_override_survives_the_shipped_default_every_time_init_runs(self) -> None:
        by_hand = self.hold_review_off_by_hand()

        self.split_with_the_shipped_default()
        self.split_with_the_shipped_default()

        assert self.review_override() == by_hand

    def test_a_deliberate_review_off_override_survives_an_explicit_value_that_does_not_name_review(self) -> None:
        for disabled_loops in ("inbox,directive_loop", "inbox", ""):
            with self.subTest(disabled_loops=disabled_loops):
                by_hand = self.hold_review_off_by_hand()

                self.split(disabled_loops)
                self.split(disabled_loops)

                assert self.review_override() == by_hand

    def test_an_explicit_value_naming_review_still_holds_it_off(self) -> None:
        self.split(",".join(FLEET))

        assert [Loop.objects.get(name=name).enabled for name in FLEET] == [False, False, False]

    def test_a_loop_already_held_off_is_not_overridden_again(self) -> None:
        self.split()
        before = dict(Loop.objects.filter(name__in=ONCE_HELD_OFF_BY_DEFAULT).values_list("name", "override_set_at"))

        self.split()

        assert (
            dict(Loop.objects.filter(name__in=ONCE_HELD_OFF_BY_DEFAULT).values_list("name", "override_set_at"))
            == before
        )

    def test_a_loop_the_policy_no_longer_names_is_handed_back(self) -> None:
        self.split()

        self.split("inbox,review")

        assert Loop.objects.get(name="directive_loop").enabled is None
        assert Loop.objects.get(name="inbox").enabled is False

    def test_a_refused_hand_back_stops_the_split_naming_the_loop(self) -> None:
        self.split()
        converge, _out, err = converge_with(disabled_loops="inbox")
        commands = Commands(refuse={"loop_state override directive_loop clear": 2}, run_the_rest=True)

        with patch.object(boot_converge, "call_command", commands), pytest.raises(StepRefusedError):
            converge._split_fleet()

        assert "'t3 loop override directive_loop clear' FAILED" in err.getvalue()

    def test_it_uses_the_sanctioned_durable_override_not_the_emergency_only_disable(self) -> None:
        converge, _out, _err = converge_with()
        commands = Commands(run_the_rest=True)

        with patch.object(boot_converge, "call_command", commands):
            converge._split_fleet()

        overrides = [call for call in commands.calls if call.startswith("loop_state")]
        assert overrides == [f"loop_state override {name} off" for name in ONCE_HELD_OFF_BY_DEFAULT]


#: The loops init masked in `present` and `afk` before they were switched on.
MASKED_ON_THE_BOX = [
    "directive_loop",
    "backlog_sweep",
    "dogfood",
    "dream",
    "news",
    "docs_refresh",
    "arch_review",
]
AFK_HELD_ON_THE_BOX = ("post_evidence",)
AFK_HELD = ("review_nag_post", "colleague_pr_review", "ticket_relabel", "notion_write")


def preset_table() -> dict[str, dict[str, bool]]:
    return {mode: Mode.objects.get(name=mode).entries for mode in boot_converge.PRESET_MODES}


class TestLoopPresets(TestCase):
    def setUp(self) -> None:
        seed_default_loops_and_prompts()
        seed_default_presets_and_schedules()

    def mask_like_the_box(self) -> None:
        edits = [arg for name in MASKED_ON_THE_BOX for arg in ("--set", f"{name}=off")]
        held = [arg for name in AFK_HELD_ON_THE_BOX for arg in ("--action", f"{name}=hold")]
        for mode in boot_converge.PRESET_MODES:
            call_command("loop_preset", "edit", mode, *edits, *(held if mode == "afk" else []), stdout=StringIO())

    def test_init_leaves_a_box_masked_by_the_old_list_as_it_is_and_apply_shipped_sets_the_table(self) -> None:
        self.mask_like_the_box()
        before = preset_table()
        converge, _out, err = converge_with()

        converge._seed_loops()
        converge._apply_loop_presets()

        assert "WARN" not in err.getvalue()
        assert preset_table() == before
        call_command("loop_preset", "apply-shipped", "present", "afk", stdout=StringIO())
        shipped = {spec.name: spec.entries for spec in default_preset_specs()}
        assert preset_table() == {mode: shipped[mode] for mode in boot_converge.PRESET_MODES}
        afk = Mode.objects.get(name="afk")
        assert held_action_names(afk.allowed_actions) == list(AFK_HELD)

    def test_a_toggle_made_after_the_deploy_survives_the_next_init(self) -> None:
        converge, _out, _err = converge_with()
        converge._seed_loops()
        call_command(
            "loop_preset", "edit", "afk", "--set", "news=off", "--action", "ticket_note=hold", stdout=StringIO()
        )

        converge._seed_loops()
        converge._apply_loop_presets()

        afk = Mode.objects.get(name="afk")
        assert afk.entries["news"] is False
        assert "ticket_note" not in afk.allowed_actions

    def test_an_empty_list_applies_no_edit(self) -> None:
        before = dict(Mode.objects.values_list("name", "entries"))
        converge, _out, _err = converge_with()

        converge._apply_loop_presets()

        assert dict(Mode.objects.values_list("name", "entries")) == before

    def test_a_named_loop_is_held_off_in_present_and_afk_and_an_unknown_one_warns(self) -> None:
        converge, _out, err = converge_with(preset_loops_off=" retired_loop, directive_loop ")

        converge._apply_loop_presets()

        assert "names unknown loop 'retired_loop'" in err.getvalue()
        assert [entries["directive_loop"] for entries in preset_table().values()] == [False, False]
        assert Mode.objects.get(name="maintenance").entries["directive_loop"] is True

    def test_a_loop_teatree_no_longer_ships_is_skipped_with_a_line_not_warned_as_unknown(self) -> None:
        converge, out, err = converge_with(preset_loops_off="devops_thread, directive_loop")

        converge._apply_loop_presets()

        assert "FACTORY_PRESET_LOOPS_OFF names devops_thread, which teatree no longer ships; skipped" in out.getvalue()
        assert "unknown loop" not in err.getvalue()
        assert [entries["directive_loop"] for entries in preset_table().values()] == [False, False]

    def test_every_held_loop_list_is_read_through_the_one_removed_loop_filter(self) -> None:
        tree = ast.parse(Path(boot_converge.__file__).read_text(encoding="utf-8"))
        calls = [node.func for node in ast.walk(tree) if isinstance(node, ast.Call)]

        assert len([call for call in calls if isinstance(call, ast.Name) and call.id == "named_loops"]) == 1

    def test_a_refused_edit_warns_and_the_other_mode_is_still_edited(self) -> None:
        for refused_mode in boot_converge.PRESET_MODES:
            with self.subTest(refused=refused_mode):
                converge, _out, err = converge_with(preset_loops_off="directive_loop")
                refusing = Commands(
                    refuse={f"loop_preset edit {refused_mode} --set directive_loop=off": 2}, run_the_rest=True
                )

                with patch.object(boot_converge, "call_command", refusing):
                    converge._apply_loop_presets()

                assert f"could not edit loop preset '{refused_mode}'" in err.getvalue()
                assert len([call for call in refusing.calls if call.startswith("loop_preset edit")]) == 2


class TestSlackWiring(TestCase):
    def wire(self, *, bot_held: bool = True) -> tuple[StringIO, StringIO, Commands]:
        converge, out, err = converge_with()
        commands = Commands(refuse={} if bot_held else {SLACK_BOT_HELD: 1}, run_the_rest=True)
        commands.refuse.setdefault(SLACK_BOT_HELD, 0)
        with patch.object(boot_converge, "call_command", commands):
            converge._wire_slack()
        return out, err, commands

    def test_the_wiring_is_merged_into_the_stored_registry_and_every_other_key_survives(self) -> None:
        ConfigSetting.objects.set_value("overlays", RICH_REGISTRY)

        out, _err, _commands = self.wire()

        stored = ConfigSetting.objects.get_effective("overlays")
        assert stored == {**RICH_REGISTRY, OVERLAY: {**RICH_REGISTRY[OVERLAY], **WIRING}}
        assert "wired overlays.t3-teatree Slack to the factory bot" in out.getvalue()

    def test_a_stored_key_of_a_removed_cap_rides_through_the_wiring_merge(self) -> None:
        ConfigSetting.objects.set_value("overlays", {OVERLAY: {"headless_agent_max_live": 1}})

        out, _err, _commands = self.wire()

        assert ConfigSetting.objects.get_effective("overlays") == {OVERLAY: {"headless_agent_max_live": 1, **WIRING}}
        assert "wired overlays.t3-teatree Slack to the factory bot" in out.getvalue()

    def test_a_row_that_carries_a_decided_by_trailer_when_printed_still_merges(self) -> None:
        ConfigSetting.objects.set_value("overlays", RICH_REGISTRY, authorized_by="the owner")

        self.wire()

        stored = ConfigSetting.objects.get_effective("overlays")
        assert stored == {**RICH_REGISTRY, OVERLAY: {**RICH_REGISTRY[OVERLAY], **WIRING}}

    def test_no_stored_registry_starts_from_an_empty_one(self) -> None:
        self.wire()

        assert ConfigSetting.objects.get_effective("overlays") == {OVERLAY: WIRING}

    def test_a_registry_already_wired_is_preserved_and_not_written_again(self) -> None:
        ConfigSetting.objects.set_value("overlays", {OVERLAY: WIRING})

        out, _err, commands = self.wire()

        assert "Slack ref already set - preserving" in out.getvalue()
        assert not [call for call in commands.calls if call.startswith("config_setting set overlays")]

    def test_a_venue_with_no_bot_token_stays_slack_silent_and_writes_nothing(self) -> None:
        out, _err, commands = self.wire(bot_held=False)

        assert "leaving messaging_backend as-is (Slack-silent)" in out.getvalue()
        assert not [call for call in commands.calls if call.startswith("config_setting set")]
        assert ConfigSetting.objects.get_effective("overlays") is None

    def test_a_registry_with_an_entry_that_is_not_an_object_is_left_unchanged_with_one_warning(self) -> None:
        ConfigSetting.objects.set_value("overlays", {OVERLAY: ["not", "an", "object"]})

        _out, err, commands = self.wire()

        assert len(err.getvalue().splitlines()) == 1
        assert "registry left unchanged" in err.getvalue()
        assert not [call for call in commands.calls if call.startswith("config_setting set overlays")]

    def test_a_refused_write_warns_and_init_goes_on(self) -> None:
        converge, _out, err = converge_with()
        refusing = Commands(refuse={SLACK_BOT_HELD: 0}, run_the_rest=True)
        original = refusing.__call__

        def refuse_the_write(name: str, *arguments: str, **options: object) -> None:
            if name == "config_setting":
                raise SystemExit(2)
            original(name, *arguments, **options)

        with patch.object(boot_converge, "call_command", refuse_the_write):
            converge._wire_slack()

        assert "could not write overlays Slack wiring - skipping" in err.getvalue()

    def test_the_slack_stage_wires_and_opens_the_dm_channels_without_running_any_other_step(self) -> None:
        converge, out, _err = converge_with()
        commands = Commands(refuse={SLACK_BOT_HELD: 0}, run_the_rest=True)

        with patch.object(boot_converge, "call_command", commands):
            converge.run([Stage.SLACK])

        assert commands.calls[0] == SLACK_BOT_HELD
        assert [match["name"] for match in STEP_LINE.finditer(out.getvalue())] == [
            "slack-wiring",
            "slack-dm-channels",
            "converge-slack",
        ]


class TestOwnerAsksSwitchedOnAtDeploy(TestCase):
    def switch(self) -> tuple[StringIO, StringIO, Commands]:
        converge, out, err = converge_with()
        commands = Commands(run_the_rest=True)
        with patch.object(boot_converge, "call_command", commands):
            converge.run([Stage.SETTLE])
        return out, err, commands

    def test_the_deploy_writes_both_keys_on_keeps_every_other_key_and_reads_them_back_on(self) -> None:
        ConfigSetting.objects.set_value("overlays", RICH_REGISTRY)

        out, err, _commands = self.switch()

        stored = ConfigSetting.objects.get_effective("overlays")
        assert stored[OVERLAY] == {**RICH_REGISTRY[OVERLAY], LOOP_ENABLED: True, COORDINATOR_WATCH_ENABLED: True}
        assert stored["t3-other"] == RICH_REGISTRY["t3-other"]
        assert (loop_enabled(), coordinator_watch_enabled()) == (True, True)
        assert "factory-init: read back owner_asks_loop_enabled=True coordinator_watch_enabled=True" in out.getvalue()
        assert "owner-asks" not in err.getvalue()

    def test_each_stored_false_switch_is_written_back_on_at_every_deploy(self) -> None:
        ConfigSetting.objects.set_value("overlays", {OVERLAY: {LOOP_ENABLED: False, COORDINATOR_WATCH_ENABLED: False}})

        out, err, _commands = self.switch()

        assert ConfigSetting.objects.get_effective("overlays")[OVERLAY] == {
            LOOP_ENABLED: True,
            COORDINATOR_WATCH_ENABLED: True,
        }
        assert "owner_asks_loop_enabled=True coordinator_watch_enabled=True" in out.getvalue()
        assert " is off" not in err.getvalue()

    def test_a_second_deploy_writes_nothing(self) -> None:
        self.switch()

        _out, _err, commands = self.switch()

        assert not [call for call in commands.calls if call.startswith("config_setting set overlays")]


class TestMergedSlackRegistry:
    def test_it_returns_none_for_a_registry_that_already_carries_the_wiring(self) -> None:
        assert merged_slack_registry({OVERLAY: {**WIRING, "extra": 1}}, OVERLAY, TOKEN_REF) is None

    def test_it_keeps_a_stored_reference_over_the_one_offered(self) -> None:
        registry = {OVERLAY: {"messaging_backend": "slack", "slack_token_ref": "old/ref"}}
        assert merged_slack_registry(registry, OVERLAY, TOKEN_REF) is None

    def test_it_wires_the_backend_of_a_row_that_has_a_stored_reference(self) -> None:
        registry = {OVERLAY: {"slack_token_ref": "old/ref", "slack_dm_channel_id": "kept"}}
        assert merged_slack_registry(registry, OVERLAY, TOKEN_REF) == {
            OVERLAY: {"slack_token_ref": "old/ref", "slack_dm_channel_id": "kept", "messaging_backend": "slack"}
        }

    def test_it_seeds_a_row_with_no_reference(self) -> None:
        registry = {OVERLAY: {"messaging_backend": "slack"}}
        assert merged_slack_registry(registry, OVERLAY, TOKEN_REF) == {OVERLAY: WIRING}

    @pytest.mark.parametrize("registry", [None, [], "text", {OVERLAY: "text"}, {OVERLAY: None}])
    def test_it_refuses_a_registry_it_cannot_merge_into(self, registry: object) -> None:
        with pytest.raises(boot_converge.UnusableRegistryError):
            merged_slack_registry(registry, OVERLAY, TOKEN_REF)


class TestLoopNames:
    def test_blanks_and_empty_fields_are_dropped_in_order(self) -> None:
        assert named_loops(" inbox, ,review ,\tdirective_loop,") == ["inbox", "review", "directive_loop"]

    def test_an_empty_list_names_nothing(self) -> None:
        assert named_loops("") == []
