"""The probe reads the deployment mode back; any token works in either mode, so only an unreadable entry is red."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from types import SimpleNamespace
from unittest.mock import patch

from django.test import TestCase

from teatree.box_probe import box_probe_mode
from teatree.box_probe.box_probe_mode import DEPLOYMENT_MODE_CHECK, deployment_mode_row
from teatree.box_probe.box_probe_rows import State
from teatree.core.models import ConfigSetting
from teatree.deployment_mode import MODE_SETTING, OFF, SELF_IMPROVE_OBSERVE_SETTING, SLACK_OWNER_DM_ONLY_SETTING
from teatree.loops.preset_seed import seed_default_presets_and_schedules
from teatree.seam_default.credentials import FACTORY_OVERLAY
from teatree.utils.secrets import SecretStoreError, use_store
from tests._memory_secret_store import HeldEntries
from tests.test_deployment_mode import PERSONAL, deployed

BOT_TOKEN = "bot-fixture"
OWN_LOGIN = "own-login-fixture"
OWN_ENTRY = "venue/gitlab-login"
BOT_ENTRY = "venue/gitlab-bot"


class _StoreRefusing(HeldEntries):
    def __init__(self, entries: Mapping[str, str], refused: str) -> None:
        super().__init__(entries)
        self.refused = refused

    def read(self, key: str) -> str | None:
        if key == self.refused:
            msg = f"{key} could not be read"
            raise SecretStoreError(msg)
        return super().read(key)


@contextmanager
def forge_entries(*, bot: str, own: str, refused: str = "") -> Iterator[None]:
    """The venue's two GitLab routes, read through the real resolvers from a store holding *bot* and *own*."""
    ConfigSetting.objects.set_value("gitlab_token_pass_key", OWN_ENTRY, scope=FACTORY_OVERLAY)
    ConfigSetting.objects.set_value("gitlab_factory_bot_token_pass_key", BOT_ENTRY, scope=FACTORY_OVERLAY)
    held = {entry: value for entry, value in ((OWN_ENTRY, own), (BOT_ENTRY, bot)) if value}
    with use_store(_StoreRefusing(held, refused)):
        yield


CASES = (
    ("company with a bot", {}, BOT_TOKEN, OWN_LOGIN, State.OK),
    ("company without a bot", {}, "", OWN_LOGIN, State.OK),
    ("personal without a bot", PERSONAL, "", OWN_LOGIN, State.OK),
    ("personal whose bot entry is its own login", PERSONAL, OWN_LOGIN, OWN_LOGIN, State.OK),
    ("personal whose bot entry is another identity", PERSONAL, BOT_TOKEN, OWN_LOGIN, State.OK),
    ("a switch set beside the mode", {**PERSONAL, SELF_IMPROVE_OBSERVE_SETTING: OFF}, "", "", State.OK),
)


class TestDeploymentModeRow(TestCase):
    def setUp(self) -> None:
        seed_default_presets_and_schedules()

    def test_the_mode_against_the_forge_identities_with_every_switch_and_the_database_posture(self) -> None:
        for label, env, bot_token, own_login, state in CASES:
            with self.subTest(label), deployed(env), forge_entries(bot=bot_token, own=own_login):
                row = deployment_mode_row()

                assert (row.check, row.state) == (DEPLOYMENT_MODE_CHECK, state)
                assert f"{MODE_SETTING}={'personal' if env else 'company'}" in row.detail
                assert f"{SELF_IMPROVE_OBSERVE_SETTING}=" in row.detail
                assert "loop(s) admitted" in row.detail

    def test_an_unknown_mode_is_red(self) -> None:
        with deployed({MODE_SETTING: "personl"}), forge_entries(bot="", own=""):
            assert deployment_mode_row().state is State.RED

    def test_a_bot_entry_the_store_could_not_read_is_red_in_either_mode(self) -> None:
        for label, env in (("company", {}), ("personal", PERSONAL)):
            with self.subTest(label), deployed(env), forge_entries(bot=BOT_TOKEN, own=OWN_LOGIN, refused=BOT_ENTRY):
                row = deployment_mode_row()

                assert row.state is State.RED
                assert "the forge bot entry is unreadable" in row.detail

    def test_the_own_login_is_never_read_so_an_unreadable_one_leaves_either_mode_green(self) -> None:
        for label, env in (("company", {}), ("personal", PERSONAL)):
            with self.subTest(label), deployed(env), forge_entries(bot=BOT_TOKEN, own=OWN_LOGIN, refused=OWN_ENTRY):
                assert deployment_mode_row().state is State.OK


@dataclass
class _SlackConfig:
    stored_profile: object = None
    messaging_backend: str = "slack"
    slack_user_id: str = "UOWNERSELF"
    slack_dm_channel_id: str = "DOWNERSELF"

    def registry_value(self, _key: str) -> object:
        return self.stored_profile


PINNED = {SLACK_OWNER_DM_ONLY_SETTING: "on"}
SLACK_PIN_CASES = (
    ("pinned and complete", PINNED, _SlackConfig(), State.OK, ""),
    ("pinned, registry says full", PINNED, _SlackConfig(stored_profile="full"), State.RED, "slack_scope_profile=full"),
    ("pinned, no owner id", PINNED, _SlackConfig(slack_user_id=""), State.RED, "admits nobody"),
    ("pinned, no DM id", PINNED, _SlackConfig(slack_dm_channel_id=""), State.RED, "admits nobody"),
    ("pinned, no Slack at all", PINNED, _SlackConfig(messaging_backend="noop", slack_user_id=""), State.OK, ""),
    ("unpinned, registry says full", {}, _SlackConfig(stored_profile="full", slack_user_id=""), State.OK, ""),
)


class TestTheSlackPinOnTheModeRow(TestCase):
    def setUp(self) -> None:
        seed_default_presets_and_schedules()

    def test_a_pinned_bot_that_would_be_silent_without_an_error_is_red(self) -> None:
        for label, env, config, state, reason in SLACK_PIN_CASES:
            with (
                self.subTest(label),
                deployed(env),
                forge_entries(bot=BOT_TOKEN, own=OWN_LOGIN),
                patch.object(box_probe_mode, "get_overlay", return_value=SimpleNamespace(config=config)),
            ):
                row = deployment_mode_row()

                assert row.state is state
                assert reason in row.detail
