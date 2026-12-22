"""A deployed venue reads every name from the mounted Secret Manager file of its container, and nothing else."""

import json
import os
from datetime import timedelta
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
from django.test import TestCase
from django.utils import timezone

from teatree.agents._runner_env import _provider_child_env
from teatree.agents.credential_owner import credential_owner
from teatree.agents.harness_dispatch import falls_through_to_a_later_candidate
from teatree.agents.provider_lane import lane_available
from teatree.agents.pydantic_ai_config import OpenAICompatibleLaneConfig, build_openai_compatible_provider
from teatree.agents.pydantic_ai_turn import SessionRun
from teatree.agents.runner import run_agent
from teatree.boot.boot_model_lane import ModelLane
from teatree.box_probe.box_probe_rows import State
from teatree.box_probe.box_probe_secrets import secrets_rows
from teatree.config import AgentHarnessProvider
from teatree.core.models import ConfigSetting, Session, Task
from teatree.credential_config import LIST_SETTING, PassPathSelector, TokenKind, resolve_api_key_credential
from teatree.credential_health import RECHECK_EVERY, SourceHealth
from teatree.credential_recovery import release_recovered_accounts, set_account_aside
from teatree.forge_identity.forge_auth import ForgeLogin
from teatree.forge_writer.secret_fetch import fetch_secret
from teatree.llm.credentials import CredentialError
from teatree.llm.usage_tee import UsageTee
from teatree.operators.operator_link import invite
from teatree.ops.models import Operator, UserSecret
from teatree.ops.models.operator import OperatorRole
from teatree.secret_store import secret_registry
from teatree.secret_store.secret_manager import mounted_accounts, unread_containers
from teatree.utils.secrets import SecretNotFoundError, SecretStoreError, read_pass, read_pass_required, write_pass
from tests._factory_store_fakes import CANARY, GITLAB_SECRET, fake_venue
from tests.factories import planned_ticket

# The names an operator types: pinned as literals so a rename in the module fails these tests.
MOUNT_DIR_SETTING = "FACTORY_SECRET_DIR"
METADATA_GUARD_SETTING = "FACTORY_METADATA_GUARD"
RETIRED_STORE_SETTING = "FACTORY_SECRET_STORE"


@pytest.mark.real_secret_store
class TestTheMountIsTheOnlySource(TestCase):
    def test_a_platform_name_reads_its_cluster_container_and_asks_secret_manager_nothing(self) -> None:
        with fake_venue() as venue:
            venue.mount_file(GITLAB_SECRET, CANARY)

            assert read_pass("gitlab/pat") == CANARY
            assert venue.gcloud_calls == []
            assert venue.pass_calls == []

    def test_every_read_sees_the_file_as_it_is_now(self) -> None:
        with fake_venue() as venue:
            venue.mount_file(GITLAB_SECRET, "first")
            assert read_pass("gitlab/pat") == "first"

            venue.mount_file(GITLAB_SECRET, "second")

            assert read_pass("gitlab/pat") == "second"

    def test_the_retired_store_setting_changes_nothing(self) -> None:
        with fake_venue() as venue, patch.dict(os.environ, {RETIRED_STORE_SETTING: "file"}):
            venue.mount_file(GITLAB_SECRET, CANARY)

            assert read_pass("gitlab/pat") == CANARY

    def test_the_metadata_guard_does_not_block_the_directory(self) -> None:
        with fake_venue() as venue, patch.dict(os.environ, {METADATA_GUARD_SETTING: "required"}):
            venue.mount_file("factory-slack-bot-token", CANARY)

            assert read_pass("host-factory/slack-bot") == CANARY

    def test_a_write_and_a_removal_are_refused_naming_the_secret_to_change(self) -> None:
        with fake_venue(), pytest.raises(SecretStoreError, match=GITLAB_SECRET):
            write_pass("gitlab/pat", CANARY)


@pytest.mark.real_secret_store
class TestAMissingSecretIsNamedAndStopsNothing(TestCase):
    def test_a_missing_file_reads_as_absent_and_is_named_with_its_container(self) -> None:
        with fake_venue():
            assert read_pass("gitlab/pat") == ""
            with pytest.raises(SecretNotFoundError):
                read_pass_required("gitlab/pat")

            assert GITLAB_SECRET in unread_containers()["gitlab/pat"]

    def test_an_optional_secret_whose_file_is_absent_reads_as_absent_quietly(self) -> None:
        with fake_venue():
            assert read_pass(secret_registry.GITHUB_BOT.label) == ""

            assert secret_registry.GITHUB_BOT.label not in unread_containers()

    def test_an_unreadable_file_reads_as_absent_and_is_named(self) -> None:
        with fake_venue() as venue:
            (venue.mount / GITLAB_SECRET).mkdir()

            assert read_pass("gitlab/pat") == ""
            assert "unreadable" in unread_containers()["gitlab/pat"]

    def test_a_name_no_container_holds_reads_as_absent_and_is_named(self) -> None:
        with fake_venue():
            assert read_pass("dev/psql") == ""

            assert "no container" in unread_containers()["dev/psql"]

    def test_the_probe_names_each_secret_read_but_not_mounted_and_shows_no_value(self) -> None:
        with fake_venue() as venue:
            venue.mount_file("factory-user-claude-ada--max", CANARY)
            read_pass("gitlab/pat")

            (row,) = secrets_rows()

        assert row.state is State.RED
        assert GITLAB_SECRET in row.detail
        assert CANARY not in row.detail

    def test_a_venue_with_no_mount_is_a_red_probe_row(self) -> None:
        with fake_venue(mounted=False):
            (row,) = secrets_rows()

        assert row.state is State.RED


@pytest.mark.real_secret_store
class TestTheMaps(TestCase):
    def test_a_test_login_is_its_label_key_in_the_e2e_logins_map(self) -> None:
        with fake_venue() as venue:
            logins = {secret_registry.E2E_LOGIN.label: "pw-e2e"}
            venue.mount_file("factory-e2e-logins", json.dumps(logins))

            assert read_pass(secret_registry.E2E_LOGIN.label) == "pw-e2e"

    def test_a_map_without_the_label_reads_as_absent(self) -> None:
        with fake_venue() as venue:
            venue.mount_file("factory-e2e-logins", json.dumps({"another/label": "pw"}))

            assert read_pass(secret_registry.E2E_LOGIN.label) == ""

    def test_a_map_that_is_not_a_json_object_reads_as_absent_and_is_named(self) -> None:
        with fake_venue() as venue:
            venue.mount_file("factory-e2e-logins", "not json")

            assert read_pass(secret_registry.E2E_LOGIN.label) == ""
            assert "factory-e2e-logins" in unread_containers()[secret_registry.E2E_LOGIN.label]


@pytest.mark.real_secret_store
class TestAPersonsSecret(TestCase):
    def test_a_claude_login_named_by_handle_reads_that_persons_user_secret(self) -> None:
        with fake_venue() as venue:
            venue.mount_file("factory-user-claude-ada-byron--max", CANARY)

            assert read_pass("anthropic/ada-byron--max/oauth-token") == CANARY

    def test_an_account_named_by_email_has_no_user_secret_and_reads_as_absent(self) -> None:
        with fake_venue():
            assert read_pass("anthropic/jane@example.com/oauth-token") == ""


class TestThePoolIsTheMountedLogins(TestCase):
    @pytest.mark.real_secret_store
    def test_an_unreadable_service_key_never_advances_to_a_later_route(self) -> None:
        with fake_venue() as venue:
            (venue.mount / "factory-model-api-key").write_bytes(b"\xff")
            for _ in range(2):
                with pytest.raises(SecretStoreError) as caught:
                    resolve_api_key_credential().resolve()
                later = Mock(return_value=True)
                assert not falls_through_to_a_later_candidate(caught.value, later_candidate=later)
                later.assert_not_called()

    @pytest.mark.real_secret_store
    def test_a_compatible_route_checks_instance_ownership_before_offering_the_lane(self) -> None:
        base_url = "https://api.example.invalid/v1"
        ConfigSetting.objects.set_value("openai_compatible_base_url", base_url)
        with fake_venue() as venue, patch.dict(os.environ, {"OPENAI_COMPATIBLE_API_KEY": ""}):
            venue.mount_file("factory-user-anthropic-ada--org", CANARY)
            venue.mount_file("factory-model-api-key", "instance-value")
            for entry, available in (("anthropic/ada--org/api-key", False), ("model/api-key", True)):
                ConfigSetting.objects.set_value("openai_compatible_credential_entry", entry)
                assert lane_available(AgentHarnessProvider.OPENAI_COMPATIBLE.value, scope="") is available

    @pytest.mark.real_secret_store
    def test_the_instance_environment_key_signs_before_a_configured_personal_entry_is_read(self) -> None:
        base_url = "https://api.example.invalid/v1"
        ConfigSetting.objects.set_value("openai_compatible_base_url", base_url)
        ConfigSetting.objects.set_value("openai_compatible_credential_entry", "anthropic/ada--org/api-key")
        run = SessionRun(session_id="test-run", usage_tee=UsageTee())
        with fake_venue() as venue, patch.dict(os.environ, {"OPENAI_COMPATIBLE_API_KEY": "environment-value"}):
            venue.mount_file("factory-user-anthropic-ada--org", CANARY)
            assert lane_available(AgentHarnessProvider.OPENAI_COMPATIBLE.value, scope="")
            provider = build_openai_compatible_provider(
                OpenAICompatibleLaneConfig(
                    base_url=base_url, lane="factory", credential_entry="anthropic/ada--org/api-key"
                ),
                run,
            )
            assert provider.client.api_key == "environment-value"

    @pytest.mark.real_secret_store
    def test_the_compatible_provider_signs_only_with_the_instance_key(self) -> None:
        base_url = "https://api.example.invalid/v1"
        run = SessionRun(session_id="test-run", usage_tee=UsageTee())
        with fake_venue() as venue, patch.dict(os.environ, {"OPENAI_COMPATIBLE_API_KEY": ""}):
            venue.mount_file("factory-user-anthropic-ada--org", CANARY)
            venue.mount_file("factory-model-api-key", "instance-value")
            with pytest.raises(CredentialError, match="instance"):
                build_openai_compatible_provider(
                    OpenAICompatibleLaneConfig(
                        base_url=base_url, lane="factory", credential_entry="anthropic/ada--org/api-key"
                    ),
                    run,
                )
            provider = build_openai_compatible_provider(
                OpenAICompatibleLaneConfig(base_url=base_url, lane="factory", credential_entry="model/api-key"), run
            )
            assert provider.client.api_key == "instance-value"

    @pytest.mark.real_secret_store
    def test_an_admin_with_an_enrolled_key_owns_the_run_before_the_mount_and_on_retry(self) -> None:
        operator = Operator.objects.create(gitlab_handle="ada", slack_id="U0ADA", role=OperatorRole.ADMIN)
        assert invite("ada").user.is_superuser
        enrolled = UserSecret.objects.create(
            operator=operator,
            kind="anthropic",
            label="org",
            container_id="factory-user-anthropic-ada--org",
            fingerprint="f",
        )
        ticket = planned_ticket()
        ticket.record_requester("gitlab:ada")
        task = Task.objects.create(ticket=ticket, session=Session.objects.create(ticket=ticket, agent_id="agent-1"))
        with fake_venue() as venue:
            venue.mount_file("factory-model-api-key", "instance-value")
            assert credential_owner(task).key == "gitlab:ada"
            attempt = run_agent(task, phase="coding", overlay_skill_metadata={})
            assert "no AI credential" in attempt.error
            assert attempt.account_owner == "gitlab:ada"
            assert attempt.cost_usd is None
            enrolled.delete()
            task.refresh_from_db()
            task.reopen()
            retry = run_agent(task, phase="coding", overlay_skill_metadata={})
            assert "no AI credential" in retry.error
            assert retry.account_owner == attempt.account_owner

    @pytest.mark.real_secret_store
    def test_instance_selection_stops_on_a_mounted_account_of_unknown_ownership(self) -> None:
        ConfigSetting.objects.set_value(LIST_SETTING[TokenKind.OAUTH], ["configured/fallback"])
        with fake_venue() as venue:
            venue.mount_file("factory-user-claude-ada-byron--max", CANARY)
            with pytest.raises(SecretStoreError):
                PassPathSelector().select(TokenKind.OAUTH)

    @pytest.mark.real_secret_store
    def test_unpinned_mounted_dispatch_records_the_instance_login_it_uses(self) -> None:
        with fake_venue() as venue, patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": ""}):
            venue.mount_file("factory-model-login", CANARY)
            credential = _provider_child_env(None)
            assert credential.env is not None
            assert credential.env["CLAUDE_CODE_OAUTH_TOKEN"] == CANARY
            assert (credential.account, credential.pool.owner, credential.pool.kind) == (
                "model/subscription",
                "instance",
                TokenKind.OAUTH,
            )
            assert ModelLane.read("").oauth_held == 1

    def test_an_unpinned_mounted_dispatch_requires_a_readable_listing(self) -> None:
        with fake_venue() as venue:
            venue.mount.rmdir()
            with pytest.raises(SecretStoreError):
                _provider_child_env(None)

    def test_an_unreadable_listing_stops_selection_before_environment_fallback(self) -> None:
        with fake_venue() as venue, patch.dict(os.environ, {"ANTHROPIC_API_KEY": CANARY}):
            venue.mount.rmdir()
            with pytest.raises(SecretStoreError) as caught:
                resolve_api_key_credential().resolve()
            later = Mock(return_value=True)
            assert not falls_through_to_a_later_candidate(caught.value, later_candidate=later)
            later.assert_not_called()

    @pytest.mark.real_secret_store
    def test_only_the_service_key_signs_and_a_personal_key_is_never_probed(self) -> None:
        operator = Operator.objects.create(gitlab_handle="ada.byron", slack_id="U0ADA", role=OperatorRole.COLLABORATOR)
        invite("ada.byron")
        container = "factory-user-anthropic-ada-byron--org"
        path = "anthropic/ada-byron--org/api-key"
        UserSecret.objects.create(
            operator=operator, kind="anthropic", label="org", container_id=container, fingerprint="f", state="active"
        )
        with fake_venue() as venue, patch("teatree.credential_recovery.read_api_key_status") as probe:
            venue.mount_file(container, CANARY)
            venue.mount_file("factory-model-api-key", "instance-value")
            assert resolve_api_key_credential().resolve() == "instance-value"
            now = timezone.now()
            set_account_aside(path, SourceHealth.INVALID, now=now)
            release_recovered_accounts(now + RECHECK_EVERY + timedelta(minutes=1))
            probe.assert_not_called()

    def test_the_listing_names_every_mounted_account_file_of_a_kind(self) -> None:
        with fake_venue() as venue:
            for name in ("factory-user-claude-ada-byron--max", "factory-user-anthropic-ada-byron--org", "..data"):
                venue.mount_file(name, "x")

            assert mounted_accounts("oauth") == ["anthropic/ada-byron--max/oauth-token"]
            assert mounted_accounts("api_key") == ["anthropic/ada-byron--org/api-key"]

    def test_a_persons_listing_names_only_the_accounts_their_active_rows_hold(self) -> None:
        ada = Operator.objects.create(gitlab_handle="ada.byron", slack_id="U0ADA", role=OperatorRole.COLLABORATOR)
        invite("ada.byron")
        for kind, label, state in (
            ("claude", "max", "active"),
            ("claude", "old", "removed"),
            ("anthropic", "org", "active"),
        ):
            UserSecret.objects.create(
                operator=ada,
                kind=kind,
                label=label,
                container_id=f"factory-user-{kind}-ada-byron--{label}",
                fingerprint="f",
                state=state,
            )
        with fake_venue() as venue:
            for name in (
                "factory-user-claude-ada-byron--max",
                "factory-user-claude-ada-byron--old",
                "factory-user-claude-ada-byron--unrecorded",
                "factory-user-claude-ada-byron-2--max",
                "factory-user-claude-grace--team",
                "factory-user-anthropic-ada-byron--org",
            ):
                venue.mount_file(name, "x")

            assert mounted_accounts("oauth", "gitlab:ada.byron") == ["anthropic/ada-byron--max/oauth-token"]
            assert mounted_accounts("api_key", "gitlab:ada.byron") == ["anthropic/ada-byron--org/api-key"]
            assert mounted_accounts("oauth", "gitlab:nobody-registered") == []
            assert len(mounted_accounts("oauth") or []) == 5

    def test_init_counts_the_mounted_logins_and_counts_nothing_without_a_mount(self) -> None:
        with fake_venue() as venue:
            venue.mount_file("factory-user-claude-ada--max", "x")
            mounted = ModelLane.read("t3-teatree")
        with fake_venue(mounted=False):
            unmounted = ModelLane.read("t3-teatree")

        assert (mounted.oauth_held, mounted.api_key_held) == (1, 0)
        assert (unmounted.oauth_held, unmounted.api_key_held) == (None, None)


class TestTheWriterReadsTheCleanIdFirst:
    def test_the_clean_container_wins_over_the_host_file(self, tmp_path: Path) -> None:
        (tmp_path / GITLAB_SECRET).write_text("clean\n", encoding="utf-8")
        (tmp_path / "host-factory-gitlab-token").write_text("vm-box\n", encoding="utf-8")

        with patch.dict(os.environ, {MOUNT_DIR_SETTING: str(tmp_path)}):
            assert fetch_secret("host-factory-gitlab-token").strip() == "clean"

    def test_without_the_clean_container_the_host_file_is_read(self, tmp_path: Path) -> None:
        (tmp_path / "host-factory-gitlab-token").write_text("vm-box\n", encoding="utf-8")

        with patch.dict(os.environ, {MOUNT_DIR_SETTING: str(tmp_path)}):
            assert fetch_secret("host-factory-gitlab-token").strip() == "vm-box"


@pytest.mark.real_secret_store
class TestInitLogsInFromTheDirectory(TestCase):
    def test_forge_auth_writes_the_git_login_from_the_bot_container(self) -> None:
        with fake_venue() as venue:
            venue.mount_file(GITLAB_SECRET, CANARY)
            login = ForgeLogin(venue.home)

            assert login.materialise() is True
            assert CANARY in login.git_credentials.read_text(encoding="utf-8")
