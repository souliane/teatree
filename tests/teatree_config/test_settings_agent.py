"""Agent declaration group remains a flat dataclass base; only the owner sets the decision model."""

from io import StringIO
from unittest.mock import patch

import pytest
from asgiref.sync import async_to_sync
from django.core.management import call_command
from django.test import TestCase

from teatree.agents.decision import Backend, Endpoint, endpoint
from teatree.config.agent_enums import DecisionModelMode
from teatree.config.settings_agent import _ModeHarnessSettings
from teatree.core.models import ConfigSetting
from teatree.core.session_identity import LOOP_RUNNER_SESSION_ID, RUNNER_PID_ENV, RUNNER_SESSION_ENV
from teatree.mcp.server import build_server
from tests.teatree_mcp._call_tool_result import payloads

URL = "http://decision-model.example.invalid:8080"
DECISION_MODEL_WRITES = (
    ("decision_model", '"yes"'),
    ("decision_model_url", f'"{URL}"'),
    ("decision_model_name", '"clef-2"'),
)


def test_agent_group_defaults() -> None:
    settings = _ModeHarnessSettings()
    assert settings.agent_harness == "claude_sdk"


class TestOnlyTheOwnerSetsTheDecisionModel(TestCase):
    def test_an_agent_cannot_set_either_setting_through_the_server(self) -> None:
        for key, value in DECISION_MODEL_WRITES:
            with self.subTest(key=key), pytest.raises(Exception, match="is not MCP-settable"):
                payloads(async_to_sync(build_server().call_tool)("config_setting_set", {"key": key, "value": value}))

            assert not ConfigSetting.objects.filter(key=key).exists()

    def test_an_unattended_run_cannot_set_either_setting(self) -> None:
        unattended = {RUNNER_SESSION_ENV: LOOP_RUNNER_SESSION_ID, RUNNER_PID_ENV: "4242"}
        for key, value in DECISION_MODEL_WRITES:
            refusal = StringIO()
            with (
                self.subTest(key=key),
                patch.dict("os.environ", unattended),
                pytest.raises(SystemExit),
            ):
                call_command("config_setting", "set", key, value, stdout=StringIO(), stderr=refusal)

            assert "not an unattended write" in refusal.getvalue()
            assert not ConfigSetting.objects.filter(key=key).exists()

    def test_the_mode_alone_turns_the_shipped_backend_on_and_the_owner_may_point_it_elsewhere(self) -> None:
        mode, *backend = DECISION_MODEL_WRITES
        assert endpoint() is None

        call_command("config_setting", "set", *mode, stdout=StringIO())
        shipped = endpoint()
        for key, value in backend:
            call_command("config_setting", "set", key, value, stdout=StringIO())

        assert shipped == Endpoint(
            DecisionModelMode.YES,
            Backend("https://api.cloudflare.com/client/v4/accounts/{account}/ai/run/@cf/cloudflare/{model}", "clef-2"),
        )
        assert endpoint() == Endpoint(DecisionModelMode.YES, Backend(URL, "clef-2"))
