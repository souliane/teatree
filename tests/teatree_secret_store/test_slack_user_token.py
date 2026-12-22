"""Each admin's own Slack user token: read only for the admin the overlay serves, never from the shared entry."""

import ast
import os
import tempfile
from pathlib import Path
from unittest.mock import patch

import pytest
from django.test import TestCase

from teatree.config.settings import TeaTreeConfig, UserSettings
from teatree.core.models import ConfigSetting
from teatree.llm.credentials import Credential
from teatree.ops.models import Operator
from teatree.ops.models.operator import OperatorRole
from teatree.seam_default.config import DefaultOverlayConfig
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.secret_store import pass_store
from teatree.secret_store.factory_secrets import MOUNT_DIR_SETTING
from teatree.secret_store.secret_registry import user_secret_id
from teatree.slack_bot import slack_client
from teatree.utils.secrets import read_pass
from tests._factory_owned import SRC_ROOT, instance_sources
from tests._factory_store_fakes import fake_venue

ADA, BOB, NOBODY = "U0ADA", "U0BOB", "U0NOBODY"
ADA_ENTRY, BOB_ENTRY, SHARED_ENTRY = "slack/user/ada.lovelace/token", "slack/user/bob/token", "slack/user-oauth-token"
ADA_TOKEN, BOB_TOKEN, SHARED_TOKEN = "xoxp-ada-canary", "xoxp-bob-canary", "xoxp-shared-canary"
FACTORY_SRC = SRC_ROOT


class _TwoAdmins(TestCase):
    def setUp(self) -> None:
        Operator.objects.create(gitlab_handle="Ada.Lovelace", slack_id=ADA, role=OperatorRole.ADMIN)
        Operator.objects.create(gitlab_handle="bob", slack_id=BOB, role=OperatorRole.ADMIN)

    def serve(self, slack_id: str) -> None:
        registry = TeaTreeConfig(user=UserSettings(), raw={"overlays": {FACTORY_OVERLAY: {"slack_user_id": slack_id}}})
        serving = patch("teatree.config.load_config", return_value=registry)
        serving.start()
        self.addCleanup(serving.stop)


class TestTheOverlayReadsOnlyTheServedAdminsToken(_TwoAdmins):
    @pytest.mark.real_secret_store
    def test_both_readers_get_the_served_admins_own_token_and_never_anothers_or_the_shared_one(self) -> None:
        self.serve(ADA)
        with fake_venue() as venue:
            venue.hold(ADA_ENTRY, ADA_TOKEN)
            venue.hold(BOB_ENTRY, BOB_TOKEN)

            assert DefaultOverlayConfig(overlay_name=FACTORY_OVERLAY).get_slack_token() == ADA_TOKEN
            assert slack_client._slack_token() == ADA_TOKEN

    @pytest.mark.real_secret_store
    def test_the_served_admins_token_joins_the_resolved_credentials(self) -> None:
        self.serve(ADA)
        with fake_venue() as venue:
            venue.hold(ADA_ENTRY, ADA_TOKEN)

            token = DefaultOverlayConfig(overlay_name=FACTORY_OVERLAY).get_slack_token()

        assert token == ADA_TOKEN
        assert Credential.resolved_values() == {ADA_TOKEN}

    def test_an_admin_with_no_token_of_their_own_gets_none_while_others_exist(self) -> None:
        self.serve(ADA)
        with fake_venue() as venue:
            venue.hold(BOB_ENTRY, BOB_TOKEN)

            assert DefaultOverlayConfig(overlay_name=FACTORY_OVERLAY).get_slack_token() == ""
            with pytest.raises(slack_client.SlackAccountMissingError, match=r"slack/user/<handle>/token"):
                slack_client.read_slack_thread("C0", "1.0")

    def test_a_served_id_no_active_admin_has_reads_no_entry_at_all(self) -> None:
        self.serve(NOBODY)
        with fake_venue(), patch.object(pass_store, "read_pass", wraps=read_pass) as reads:
            assert DefaultOverlayConfig(overlay_name=FACTORY_OVERLAY).get_slack_token() == ""
            assert slack_client._slack_token() == ""

        reads.assert_not_called()

    @pytest.mark.real_secret_store
    def test_a_venue_slack_token_route_no_longer_redirects_the_read(self) -> None:
        self.serve(ADA)
        ConfigSetting.objects.set_value("slack_token_pass_key", SHARED_ENTRY, scope=FACTORY_OVERLAY)
        with fake_venue() as venue:
            venue.hold(ADA_ENTRY, ADA_TOKEN)

            assert DefaultOverlayConfig(overlay_name=FACTORY_OVERLAY).get_slack_token() == ADA_TOKEN

    @pytest.mark.real_secret_store
    def test_a_mounted_venue_reads_the_container_the_secrets_page_writes(self) -> None:
        self.serve(ADA)
        with tempfile.TemporaryDirectory() as directory:
            Path(directory, user_secret_id("slack", "Ada.Lovelace")).write_text(f"{ADA_TOKEN}\n", encoding="utf-8")
            Path(directory, user_secret_id("slack", "bob")).write_text(f"{BOB_TOKEN}\n", encoding="utf-8")
            with patch.dict(os.environ, {MOUNT_DIR_SETTING: directory}):
                assert DefaultOverlayConfig(overlay_name=FACTORY_OVERLAY).get_slack_token() == ADA_TOKEN


def _string_constants(path: Path) -> list[str]:
    return [
        node.value
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.Constant) and isinstance(node.value, str)
    ]


def _modules_spelling(spelling: str) -> set[str]:
    return {
        str(path.relative_to(FACTORY_SRC))
        for path in instance_sources()
        if any(spelling in value for value in _string_constants(path))
    }


def _modules_naming(name: str) -> set[str]:
    return {
        str(path.relative_to(FACTORY_SRC))
        for path in instance_sources()
        if any(
            (isinstance(node, ast.Name) and node.id == name) or (isinstance(node, ast.alias) and node.name == name)
            for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        )
    }


class TestOneHome:
    def test_only_the_registry_spells_a_slack_user_token_entry(self) -> None:
        assert _modules_spelling("slack/user/") == {"secret_store/secret_registry.py"}

    def test_only_the_registry_spells_and_names_the_shared_entry(self) -> None:
        assert _modules_spelling(SHARED_ENTRY) == {"secret_store/secret_registry.py"}
        assert _modules_naming("CORE_SLACK_USER_TOKEN") == {"secret_store/secret_registry.py"}

    def test_the_slack_user_token_is_read_only_in_the_credentials_home(self) -> None:
        assert _modules_naming("SLACK_USER_TOKENS") == {
            "secret_store/secret_registry.py",
            "user_secrets/slack_user_token.py",
            "slack_bot/slack_client.py",
        }
        assert not [
            str(path.relative_to(FACTORY_SRC))
            for path in instance_sources()
            if "slack_token" in _string_constants(path)
        ]
