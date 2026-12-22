"""Tests for the real LLM eval-synthesizer SEAM — tier-resolved, watchdog-bounded (§3a #1).

The synthesizer's defensive reply parsing + prompt grammar are exercised in
``test_llm_eval_proposer.py``; this mirror file pins the turn-shape concerns this seam
owns: the tier-resolved (not hardcoded) model, the model-agnostic plain-string system
prompt, and the WHOLE-turn ``asyncio.timeout`` watchdog that bounds a stalled ``claude``
connect (the prior watchdog wrapped only the response drain, so a stall hung forever).
"""

import asyncio
import os
import threading
from types import SimpleNamespace
from typing import Self
from unittest.mock import patch

import pytest
from claude_agent_sdk import ClaudeAgentOptions
from django.test import SimpleTestCase, TestCase

from teatree.agents.harness import ClaudeSdkHarness
from teatree.agents.model_tiering import resolve_tier
from teatree.core.models import ConfigSetting
from teatree.llm.credentials import CredentialError
from teatree.loops.dream import sdk_eval_synthesizer
from tests._control_store import ControlStore
from tests.teatree_agents._sdk_fake import FakeHarness, FakeHarnessSession, assistant_text, fake_sdk

_CANDIDATE: dict[str, object] = {"scenario_name": "x_under_load", "drift_rule": "d", "seed_citation": "c"}
_SLICE = "a session slice"


class SynthOptionsTierResolutionTestCase(SimpleTestCase):
    """The synthesizer turn is tier-resolved with a plain-string prompt, not a hardcoded id."""

    @pytest.fixture(autouse=True)
    def _bind_control_store(self, control_store: ControlStore) -> None:
        self.control_store = control_store

    def _options(self) -> ClaudeAgentOptions:
        harness = FakeHarness([assistant_text("{}")])
        with (
            patch("teatree.agents.one_shot.resolve_harness", return_value=harness),
            pytest.raises(ValueError, match="missing required key"),
        ):
            sdk_eval_synthesizer.sdk_spec_synthesizer(_CANDIDATE, _SLICE, child_env=_no_credentials)
        return harness.opened_options

    def test_model_defaults_to_the_cheap_tier(self) -> None:
        options = self._options()
        assert options.model == resolve_tier("cheap")

    def test_model_follows_the_cheap_tier_db_override(self) -> None:
        # RED before the fix: the model was the hardcoded ``_SYNTH_MODEL``, so an
        # ``agent_tier_models`` DB override for the cheap tier was silently ignored.
        self.control_store.set_setting("agent_tier_models", {"cheap": "vendor/custom-cheap"})
        options = self._options()
        assert options.model == "vendor/custom-cheap"

    def test_system_prompt_is_a_plain_string(self) -> None:
        overlay = SimpleNamespace(untrusted_text=SimpleNamespace(standing_line="Overlay-specific instruction."))
        with patch("teatree.agents.one_shot.overlay_loader.get_all_overlays", return_value={"example": overlay}):
            options = self._options()
        assert options.system_prompt == sdk_eval_synthesizer._SYNTH_SYSTEM_PROMPT


def _no_credentials() -> dict[str, str] | None:
    """The SimpleTestCase turns inject the credential resolver, never read the DB."""
    return None


class SdkSynthesizerGuardTestCase(SimpleTestCase):
    def test_missing_claude_binary_raises(self) -> None:
        with (
            patch("teatree.agents.one_shot.resolve_harness", new=ClaudeSdkHarness),
            patch("teatree.agents.harness.ClaudeSDKClient", side_effect=FileNotFoundError),
            pytest.raises(RuntimeError, match="FileNotFoundError"),
        ):
            sdk_eval_synthesizer.sdk_spec_synthesizer(_CANDIDATE, _SLICE, child_env=_no_credentials)

    def test_a_malformed_reply_raises_so_the_candidate_is_dropped(self) -> None:
        # A reply carrying no JSON object must RAISE, so the caller drops the candidate
        # rather than staging an unproven spec from a fake success.
        with (
            patch("teatree.agents.one_shot.resolve_harness", new=ClaudeSdkHarness),
            fake_sdk([assistant_text("not a JSON object at all")]),
            pytest.raises(ValueError, match="no JSON object"),
        ):
            sdk_eval_synthesizer.sdk_spec_synthesizer(_CANDIDATE, _SLICE, child_env=_no_credentials)


class _HangOnConnectClient:
    """A ``ClaudeSDKClient`` stand-in whose connect (``__aenter__``) never returns.

    Models a ``claude`` subprocess that stalls during spawn/handshake — the region
    the prior drain-only watchdog did NOT cover, so a real stall there hung the
    derivation forever.
    """

    def __init__(self, *, options: object = None, **_: object) -> None:
        self._options = options

    async def __aenter__(self) -> Self:
        await asyncio.sleep(30)  # connect stalls; only the whole-turn watchdog can bound it
        return self

    async def __aexit__(self, *_exc: object) -> None:
        return None

    async def query(self, prompt: str) -> None:  # pragma: no cover - connect hangs first
        return None

    async def receive_response(self) -> object:  # pragma: no cover - connect hangs first
        return
        yield  # unreachable


class SdkSynthesizerWatchdogTestCase(SimpleTestCase):
    def test_turn_is_time_bounded_when_sdk_connect_hangs(self) -> None:
        # Anti-vacuous regression pin: a stalled ``claude`` CONNECT must raise
        # TimeoutError within the whole-turn watchdog, never hang forever. RED on the
        # pre-fix drain-only watchdog; GREEN once ``asyncio.timeout`` bounds the whole
        # ``async with``. Run on a thread so a regression hangs the THREAD, not the suite.
        captured: dict[str, BaseException | None] = {}

        def _run() -> None:
            try:
                sdk_eval_synthesizer.sdk_spec_synthesizer(_CANDIDATE, _SLICE, child_env=_no_credentials)
                captured["exc"] = None
            except BaseException as exc:  # noqa: BLE001 - record whatever the turn raised
                captured["exc"] = exc

        with (
            patch.object(sdk_eval_synthesizer, "_SYNTH_WATCHDOG_SECONDS", 0.5),
            patch("teatree.agents.one_shot.resolve_harness", new=ClaudeSdkHarness),
            patch("teatree.agents.harness.ClaudeSDKClient", _HangOnConnectClient),
        ):
            thread = threading.Thread(target=_run, daemon=True)
            thread.start()
            thread.join(timeout=8)

        assert not thread.is_alive(), (
            "synthesizer SDK turn was NOT time-bounded: a stalled claude connect hangs the derivation forever"
        )
        assert isinstance(captured.get("exc"), TimeoutError), (
            f"expected the watchdog to raise TimeoutError on a stalled turn, got {captured.get('exc')!r}"
        )


class SdkSynthesizerCredentialEnvTestCase(TestCase):
    """The synthesizer authenticates its ``claude`` subprocess via the configured provider.

    Same regression class as the distiller: a system ``claude`` turn spawned with no
    credential env fails to authenticate and its reply parses as malformed, silently
    dropping every derived candidate. The reply parse is exercised elsewhere, so these
    isolate the credential-threading concern. DB access: reads ``agent_harness_provider``.
    """

    def test_options_env_pins_subscription_token(self) -> None:
        ConfigSetting.objects.set_value("agent_harness_provider", "subscription_oauth")
        with (
            patch.object(sdk_eval_synthesizer, "_parse_synthesized", return_value=object()),
            patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "oauth-x", "GIT_DIR": "/outer/.git"}),
            patch("teatree.agents.one_shot.resolve_harness", new=ClaudeSdkHarness),
            fake_sdk([assistant_text("{}")]),
        ):
            sdk_eval_synthesizer.sdk_spec_synthesizer(_CANDIDATE, _SLICE)

        options = FakeHarnessSession.last_options
        assert options is not None
        assert options.env["CLAUDE_CODE_OAUTH_TOKEN"] == "oauth-x"
        assert options.env["ANTHROPIC_API_KEY"] == ""
        assert "GIT_DIR" not in options.env

    def test_unresolvable_credential_fails_loud_before_any_turn(self) -> None:
        # An auth gap RAISES before the turn spawns, so it can never masquerade as a
        # malformed reply that silently drops the candidate. The client is never built.
        ConfigSetting.objects.set_value("agent_harness_provider", "subscription_oauth")

        def _never(*_a: object, **_k: object) -> FakeHarnessSession:
            msg = "the claude turn must not start when the credential is unresolvable"
            raise AssertionError(msg)

        with (
            patch(
                "teatree.agents._runner_env.resolve_subscription_credential",
                side_effect=CredentialError("no subscription token resolvable"),
            ),
            patch("teatree.agents.one_shot.resolve_harness", new=ClaudeSdkHarness),
            patch("teatree.agents.harness.ClaudeSDKClient", _never),
            pytest.raises(CredentialError),
        ):
            sdk_eval_synthesizer.sdk_spec_synthesizer(_CANDIDATE, _SLICE)
