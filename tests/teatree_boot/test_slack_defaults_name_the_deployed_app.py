"""On a fresh deploy every Slack default is the deployed instance's own app, and no deployed default names the host's."""

import re
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import pytest
from django.core.management import call_command
from django.test import TestCase

from teatree.boot import boot_converge
from teatree.boot.boot_converge import merged_slack_registry
from teatree.core.models import ConfigSetting
from teatree.core.overlay import OverlayConfig
from teatree.secret_store.secret_registry import DEPLOYED_SLACK_REF, HOST_SLACK_REF
from tests.teatree_boot.test_boot_converge import OVERLAY, converge_with

REPO = Path(__file__).resolve().parents[2]
DEPLOYED_SURFACES = ("src", "deploy", "ci", ".gitlab-ci.yml")
TEXT_SUFFIXES = {".py", ".sh", ".yml", ".yaml", ".toml", ".txt", ".json", ".md", ""}
REF_HOME = "src/teatree/secret_store/secret_registry.py"
SLACK_ID = re.compile(r"\b[DU]0[A-Z0-9]{8,10}\b")
STORED = "a-stored/slack"
# Example text that shows the shape of an id, not an id any default names.
SLACK_ID_EXAMPLES = frozenset({"src/teatree/cli/slack/setup.py", "src/teatree/hooks/opaque_id.py"})


def _deployed_files() -> list[Path]:
    roots = [REPO / name for name in DEPLOYED_SURFACES]
    return sorted(
        path
        for root in roots
        for path in ([root] if root.is_file() else root.rglob("*"))
        if path.is_file() and path.suffix in TEXT_SUFFIXES and "__pycache__" not in path.parts
    )


def _files_spelling(text: str) -> set[str]:
    return {
        str(path.relative_to(REPO))
        for path in _deployed_files()
        if text in path.read_text(encoding="utf-8", errors="ignore")
    }


class TestTheListenerWaitsForTheTokenItWillUse(TestCase):
    @staticmethod
    def held(*tokens: str) -> int:
        def read(name: str) -> str:
            return "token" if name in tokens else ""

        with (
            patch("teatree.utils.secrets.read_pass", side_effect=read),
            pytest.raises(SystemExit) as exit_,
        ):
            call_command(
                "factory_secrets", "slack-bot-held", "--overlay-name", OVERLAY, "--offered", DEPLOYED_SLACK_REF
            )
        return int(exit_.value.code or 0)

    def store(self, **entry: str) -> None:
        ConfigSetting.objects.set_value("overlays", {OVERLAY: {"messaging_backend": "slack", **entry}})

    def test_a_stored_ref_is_the_one_whose_bot_token_it_waits_for(self) -> None:
        self.store(slack_token_ref=STORED)

        assert self.held(f"{STORED}-bot") == 0
        assert self.held(f"{DEPLOYED_SLACK_REF}-bot") == 1

    def test_with_no_stored_ref_it_waits_for_the_one_offered(self) -> None:
        self.store()

        assert self.held(f"{DEPLOYED_SLACK_REF}-bot") == 0
        assert self.held(f"{STORED}-bot") == 1


class TestAStoredRefBeatsTheDefault:
    def test_a_row_with_a_stored_ref_keeps_it_whatever_the_environment_offers(self) -> None:
        stored = {OVERLAY: {"messaging_backend": "slack", "slack_token_ref": STORED, "slack_dm_channel_id": "kept"}}

        assert merged_slack_registry(stored, OVERLAY, DEPLOYED_SLACK_REF) is None

    def test_a_row_with_no_ref_is_seeded_with_the_one_offered(self) -> None:
        stored = {OVERLAY: {"slack_dm_channel_id": "kept"}}

        merged = merged_slack_registry(stored, OVERLAY, DEPLOYED_SLACK_REF)

        assert merged == {
            OVERLAY: {
                "slack_dm_channel_id": "kept",
                "messaging_backend": "slack",
                "slack_token_ref": DEPLOYED_SLACK_REF,
            }
        }

    def test_an_empty_stored_ref_counts_as_none(self) -> None:
        merged = merged_slack_registry({OVERLAY: {"slack_token_ref": ""}}, OVERLAY, DEPLOYED_SLACK_REF)

        assert merged is not None
        assert merged[OVERLAY]["slack_token_ref"] == DEPLOYED_SLACK_REF


class TestBootNeverMovesAStoredRef(TestCase):
    def wire(self) -> tuple[StringIO, list[str]]:
        converge, out, _err = converge_with()
        calls: list[str] = []

        def command(name: str, *arguments: str, **_options: object) -> None:
            calls.append(" ".join((name, *arguments)))

        with patch.object(boot_converge, "call_command", command):
            converge._wire_slack()
        return out, calls

    def test_the_token_it_looks_for_is_the_stored_refs_and_nothing_is_written_over_it(self) -> None:
        ConfigSetting.objects.set_value(
            "overlays", {OVERLAY: {"messaging_backend": "slack", "slack_token_ref": STORED}}
        )

        out, calls = self.wire()

        assert f"factory_secrets has {STORED}-bot" in calls
        assert not [call for call in calls if call.startswith("config_setting set overlays")]
        assert ConfigSetting.objects.get_effective("overlays")[OVERLAY]["slack_token_ref"] == STORED
        assert "no factory Slack bot token" not in out.getvalue()


class TestNoDeployedDefaultNamesTheHostApp:
    def test_the_host_ref_is_spelled_by_its_registry_rows_alone(self) -> None:
        assert _files_spelling(HOST_SLACK_REF) == {REF_HOME}

    def test_the_deployed_ref_is_declared_once(self) -> None:
        assert _files_spelling(DEPLOYED_SLACK_REF) == {REF_HOME}

    def test_no_deployed_file_names_a_slack_channel_user_or_app_id(self) -> None:
        naming = {
            str(path.relative_to(REPO)): sorted(
                set(SLACK_ID.findall(path.read_text(encoding="utf-8", errors="ignore")))
            )
            for path in _deployed_files()
            if str(path.relative_to(REPO)) not in SLACK_ID_EXAMPLES
        }

        assert {path: ids for path, ids in naming.items() if ids} == {}

    def test_the_overlay_config_defaults_name_no_app(self) -> None:
        defaults = {
            field: OverlayConfig.model_fields[field].default
            for field in ("slack_token_ref", "slack_user_id", "slack_app_id", "slack_dm_channel_id")
        }

        assert set(defaults.values()) == {""}
