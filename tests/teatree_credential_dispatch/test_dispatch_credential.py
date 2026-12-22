"""The overlay's restatement of core's system child env stays equal to core's, for every provider a box can hold."""

import os
from unittest.mock import patch

import pytest

from teatree.agents._runner_env import system_child_env
from teatree.core.models import ConfigSetting
from teatree.credential_dispatch import dispatch_child_env
from teatree.llm.credentials import CredentialError
from tests._plan_window import spend_the_ambient_login

_PLAN = {"CLAUDE_CODE_OAUTH_TOKEN": "plan-token"}
_METER = {"ANTHROPIC_API_KEY": "metered-key"}


def _ambient_env(present: dict[str, str]) -> dict[str, str]:
    inherited = {key: value for key, value in os.environ.items() if key not in _PLAN | _METER}
    return {**inherited, **present}


@pytest.mark.django_db(transaction=True)
class TestTheRestatedChildEnvEqualsCores:
    @pytest.mark.parametrize(
        ("harness", "provider", "ambient"),
        [
            ("", "", {}),
            ("", "subscription_oauth", _PLAN),
            ("", "api_key", _METER),
            ("", "subscription_then_api_key", _PLAN),
            ("pydantic_ai", "openai_compatible", {}),
        ],
        ids=["no pin", "plan", "meter", "plan then meter", "a lane that spawns no claude"],
    )
    def test_the_two_resolve_the_same_env(self, harness: str, provider: str, ambient: dict[str, str]) -> None:
        if harness:
            ConfigSetting.objects.set_value("agent_harness", harness)
        if provider:
            ConfigSetting.objects.set_value("agent_harness_provider", provider)

        with patch.dict(os.environ, _ambient_env(ambient), clear=True):
            assert dispatch_child_env() == system_child_env()

    def test_an_overlays_own_provider_row_beats_the_global_one_for_that_overlay(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "subscription_oauth")
        ConfigSetting.objects.set_value("agent_harness_provider", "api_key", "t3-teatree")
        spend_the_ambient_login()

        with patch.dict(os.environ, _ambient_env(_PLAN | _METER), clear=True):
            env = dispatch_child_env("t3-teatree")

        assert env is not None
        assert env["ANTHROPIC_API_KEY"] == _METER["ANTHROPIC_API_KEY"]
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == ""

    def test_a_pinned_plan_with_no_token_is_refused_by_both(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "subscription_oauth")

        with patch.dict(os.environ, _ambient_env({}), clear=True):
            with pytest.raises(CredentialError):
                system_child_env()
            with pytest.raises(CredentialError):
                dispatch_child_env()

    def test_the_plan_token_is_set_and_the_dispatcher_virtual_env_is_left_out(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "subscription_oauth")

        with patch.dict(os.environ, _ambient_env(_PLAN | {"VIRTUAL_ENV": "/dispatcher"}), clear=True):
            env = dispatch_child_env()

        assert env is not None
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == _PLAN["CLAUDE_CODE_OAUTH_TOKEN"]
        assert "VIRTUAL_ENV" not in env
