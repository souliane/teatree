"""The shared ``run_one_shot`` seam — tier-resolved, harness-routed, clean-room (§3a #1).

``run_one_shot`` collapses the aux one-shot call sites (Slack ``simple_answer``,
``ticket_short_describe``) onto ONE helper that resolves the abstract tier to a
concrete model id and drives the turn through the provider-agnostic harness seam.
These tests drive it end-to-end through the REAL cold-config DB (a tier override
reaches the built options) and through a REAL ``PydanticAiHarness`` under a
pydantic_ai test double (zero tokens), plus the clean-room + failure contract.
"""

import logging
import os
import traceback
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from unittest.mock import patch

import pytest
from claude_agent_sdk import AssistantMessage, ClaudeAgentOptions, TextBlock
from django.test import TestCase
from pydantic_ai.models.test import TestModel

from teatree.agents.harness import PydanticAiHarness
from teatree.agents.harness_registry import HarnessCapabilities
from teatree.agents.one_shot import OneShotError, OneShotSpec, _clean_room_options, run_one_shot, run_one_shot_strict
from teatree.agents.pydantic_ai_config import OpenAICompatibleLaneConfig, PydanticAiModelConfig
from teatree.llm.credentials import CredentialError
from tests._control_store import ControlStore
from tests._plan_window import spend_the_ambient_login
from tests.teatree_agents._sdk_fake import FakeHarness, assistant_text, result_message


class _RaisingHarness:
    """A ``Harness`` double whose ``open`` fails — exercises the degrade-to-None contract."""

    capabilities = HarnessCapabilities()

    @asynccontextmanager
    async def open(self, _options: ClaudeAgentOptions) -> AsyncGenerator[object]:
        msg = "backend unavailable"
        raise RuntimeError(msg)
        yield  # pragma: no cover — unreachable, marks this an async generator


class TestRunOneShotTierResolution:
    def test_tier_override_from_the_real_cold_db_reaches_the_built_options(self, control_store: ControlStore) -> None:
        # End-to-end through the real cold-config DB: an ``agent_tier_models``
        # row for the cheap tier is what the harness is opened with — proving the
        # turn follows a swapped tier-model, not a hardcoded id.
        control_store.set_settings({"agent_tier_models": {"cheap": "custom-cheap-x"}})
        harness = FakeHarness([assistant_text("hi"), result_message()])

        result = run_one_shot("q", OneShotSpec(system_prompt="be terse"), harness=harness)

        assert result == "hi"
        assert harness.opened_options.model == "custom-cheap-x"

    def test_default_tier_resolves_to_the_shipped_cheap_model(self) -> None:
        from teatree.agents.model_tiering import tier_models

        harness = FakeHarness([assistant_text("ok"), result_message()])
        run_one_shot("q", OneShotSpec(system_prompt="p"), harness=harness)
        assert harness.opened_options.model == tier_models()["cheap"]


class TestRunOneShotCleanRoom:
    def test_clean_room_options_are_pinned(self) -> None:
        harness = FakeHarness([assistant_text("ok"), result_message()])
        run_one_shot("q", OneShotSpec(system_prompt="whole system prompt", max_turns=1), harness=harness)
        options = harness.opened_options
        # No personal-context bias, no tools, a single stateless turn, and the
        # spec's whole system prompt (never a preset).
        assert options.setting_sources == []
        assert options.tools == []
        assert options.max_turns == 1
        assert options.system_prompt == "whole system prompt"


class TestRunOneShotFailure:
    def test_backend_failure_degrades_to_none(self) -> None:
        assert run_one_shot("q", OneShotSpec(system_prompt="p"), harness=_RaisingHarness()) is None

    def test_empty_text_degrades_to_none(self) -> None:
        harness = FakeHarness([assistant_text("   "), result_message()])
        assert run_one_shot("q", OneShotSpec(system_prompt="p"), harness=harness) is None


class TestRunOneShotPydanticAiBackend:
    """The turn drives a REAL ``PydanticAiHarness`` off-Claude — proved with a pydantic_ai double."""

    def test_pydantic_ai_backend_drives_the_turn_zero_tokens(self) -> None:
        # A REAL PydanticAiHarness (real pydantic_ai Agent + TestModel, no network,
        # no token) — the same seam ``resolve_harness`` returns for
        # ``agent_harness=pydantic_ai`` — driven end-to-end through run_one_shot.
        harness = PydanticAiHarness(model=TestModel(custom_output_text="answer from pydantic_ai"))
        result = run_one_shot("q", OneShotSpec(system_prompt="p"), harness=harness)
        assert result == "answer from pydantic_ai"


class TestOneShotRefusesBaseUrlRedirect:
    """A clean-room turn pins no credential, so it inherits an ambient redirect.

    ``run_one_shot`` swallows every exception to degrade quietly, so the guard runs in
    ``_clean_room_options`` — OUTSIDE that try — or a misconfigured turn would silently
    return ``None`` while having been redirected. Its callers post on the user's behalf
    (``simple_answer``) and describe tickets, so a silent redirect is the worst shape.
    """

    def test_the_refusal_escapes_rather_than_degrading_to_none(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.example.invalid/v1")
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat01-x")
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
        with pytest.raises(CredentialError) as excinfo:
            run_one_shot("hi", OneShotSpec(system_prompt="s"))
        assert "ANTHROPIC_BASE_URL" in str(excinfo.value)

    def test_a_metered_key_at_a_gateway_is_allowed_through(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.example.invalid/v1")
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-key")
        monkeypatch.delenv("CLAUDE_CODE_OAUTH_TOKEN", raising=False)
        _clean_room_options(OneShotSpec(system_prompt="s"))


class TestOneShotPydanticLaneCredentialRefusalRaises:
    """A credential the ``pydantic_ai`` lane resolves LAZILY inside ``open`` RAISES, never None.

    Unlike the ambient base-URL guard (checked before ``run_one_shot``'s try), this refusal
    surfaces from INSIDE the degrade-to-None try, so it must be re-raised past the blanket
    handler — a missing metered key is an operator misconfiguration to surface, not a silent
    None that strands every caller on its fallback with nothing naming the cause.
    """

    def test_refused_lazy_credential_raises_credential_error(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.delenv("ANTHROPIC_BASE_URL", raising=False)
        monkeypatch.setenv("OPENAI_COMPATIBLE_BASE_URL", "https://router.example.invalid/v1")
        monkeypatch.delenv("OPENAI_COMPATIBLE_API_KEY", raising=False)
        # model=None forces the REAL lazy credential resolution inside open() — no network
        # is reached, the credential refusal fires before the client is built. The lane's
        # model is configured so resolution reaches that credential step.
        harness = PydanticAiHarness(
            model=None,
            config=PydanticAiModelConfig(
                backend=OpenAICompatibleLaneConfig(
                    base_url="https://router.example.invalid/v1", model="vendor/some-model"
                )
            ),
        )
        with pytest.raises(CredentialError):
            run_one_shot("q", OneShotSpec(system_prompt="p"), harness=harness)

    def test_a_non_credential_backend_error_still_degrades_to_none(self) -> None:
        # The re-raise is narrow: every OTHER backend failure still collapses to None (the claude
        # lane never raises CredentialError from open()), so a best-effort aux turn never breaks.
        assert run_one_shot("q", OneShotSpec(system_prompt="p"), harness=_RaisingHarness()) is None


_LOGGED_OUT = "Not logged in · Please run /login"
# Shaped like real credentials so redaction is exercised, built from fragments so no literal is one.
_TOKEN = "-".join(["sk", "ant", "oat01", "Zq7" * 14])
_API_KEY = "-".join(["sk", "ant", "api03", "metered", "y" * 20])
_OTHER_KEY = "-".join(["sk", "ant", "api03", "must-not-ride-along", "x" * 20])


class _CliHarness(FakeHarness):
    """A harness that, like the claude_sdk lane, spawns the bundled ``claude`` CLI child."""

    capabilities = HarnessCapabilities(spawns_cli_child=True)


class TestTheCliChildGetsTheRunnersCredential:
    """The child authenticates as the configured provider says, not as whatever login the process happens to have."""

    def test_a_cli_child_is_opened_with_the_resolved_credential_env(self) -> None:
        harness = _CliHarness([assistant_text("ok"), result_message()])

        run_one_shot(
            "q", OneShotSpec(system_prompt="p"), harness=harness, child_env=lambda: {"CLAUDE_CODE_OAUTH_TOKEN": _TOKEN}
        )

        env = harness.opened_options.env
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == _TOKEN
        assert "DISABLE_COMPACT" in env

    def test_a_harness_that_spawns_no_cli_child_is_never_given_one(self) -> None:
        asked: list[str] = []

        def resolver() -> dict[str, str]:
            asked.append("asked")
            return {"CLAUDE_CODE_OAUTH_TOKEN": _TOKEN}

        harness = FakeHarness([assistant_text("ok"), result_message()])
        run_one_shot("q", OneShotSpec(system_prompt="p"), harness=harness, child_env=resolver)

        assert asked == []
        assert "CLAUDE_CODE_OAUTH_TOKEN" not in harness.opened_options.env


class _CollectedLogs(logging.Handler):
    """Every message logged while it is attached, so a test can prove a credential never reached a log."""

    def __init__(self) -> None:
        super().__init__(level=logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.messages.append(record.getMessage())


class TestTheConfiguredProviderDecidesTheCredential(TestCase):
    """The real provider resolution, through the settings and routing rows, with no injected resolver."""

    def _run(self, provider: str, env: dict[str, str]) -> tuple[dict[str, str], list[str]]:
        harness = _CliHarness([assistant_text("ok"), result_message()])
        collected = _CollectedLogs()
        root = logging.getLogger()
        previous = root.level
        root.setLevel(logging.DEBUG)
        root.addHandler(collected)
        try:
            with patch.dict(os.environ, {"T3_AGENT_HARNESS_PROVIDER": provider, **env}):
                os.environ.pop("ANTHROPIC_BASE_URL", None)
                run_one_shot("q", OneShotSpec(system_prompt="p"), harness=harness)
        finally:
            root.removeHandler(collected)
            root.setLevel(previous)
        return harness.opened_options.env, collected.messages

    def test_the_subscription_provider_hands_the_child_the_oauth_token_and_nothing_is_logged(self) -> None:
        env, messages = self._run(
            "subscription_oauth", {"CLAUDE_CODE_OAUTH_TOKEN": _TOKEN, "ANTHROPIC_API_KEY": _OTHER_KEY}
        )

        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == _TOKEN
        assert env["ANTHROPIC_API_KEY"] == ""
        assert not [message for message in messages if _TOKEN in message or _OTHER_KEY in message]

    def test_the_metered_provider_swaps_the_credential_the_other_way_once_the_login_is_spent(self) -> None:
        spend_the_ambient_login()

        env, messages = self._run("api_key", {"CLAUDE_CODE_OAUTH_TOKEN": _TOKEN, "ANTHROPIC_API_KEY": _API_KEY})

        assert env["ANTHROPIC_API_KEY"] == _API_KEY
        assert env["CLAUDE_CODE_OAUTH_TOKEN"] == ""
        assert not [message for message in messages if _API_KEY in message or _TOKEN in message]


class TestResolvingTheCredentialCanFail:
    """The credential env is read from settings and routing rows, so a failure there reaches every consumer by name."""

    def test_a_failure_while_resolving_is_a_named_failure_for_both_seams(self) -> None:

        def locked() -> dict[str, str]:
            message = "deadlock detected"
            raise RuntimeError(message)

        harness = _CliHarness([assistant_text("ok"), result_message()])

        with pytest.raises(OneShotError) as failure:
            run_one_shot_strict("q", OneShotSpec(system_prompt="p"), harness=harness, child_env=locked)
        assert failure.value.kind == "RuntimeError"
        assert failure.value.code == "unknown"
        assert run_one_shot("q", OneShotSpec(system_prompt="p"), harness=harness, child_env=locked) is None

    def test_a_credential_that_resolves_from_nowhere_still_raises(self) -> None:

        def missing() -> dict[str, str]:
            message = "no subscription credential resolves"
            raise CredentialError(message)

        harness = _CliHarness([assistant_text("ok"), result_message()])

        with pytest.raises(CredentialError):
            run_one_shot_strict("q", OneShotSpec(system_prompt="p"), harness=harness, child_env=missing)
        with pytest.raises(CredentialError):
            run_one_shot("q", OneShotSpec(system_prompt="p"), harness=harness, child_env=missing)


class _FailingHarness:
    """A CLI-spawning ``Harness`` double whose ``open`` raises the given error, as a failed child would."""

    capabilities = HarnessCapabilities(spawns_cli_child=True)

    def __init__(self, error: Exception) -> None:
        self._error = error

    @asynccontextmanager
    async def open(self, _options: ClaudeAgentOptions) -> AsyncGenerator[object]:
        raise self._error
        yield  # pragma: no cover — unreachable, marks this an async generator


class TestAnErrorResultIsNeverTheAnswer:
    """The CLI reports its own errors as ordinary assistant text; the result's error flag says it was one."""

    def test_the_logged_out_text_is_a_failure_not_an_answer(self) -> None:
        harness = FakeHarness([assistant_text(_LOGGED_OUT), result_message(is_error=True, result=_LOGGED_OUT)])

        assert run_one_shot("q", OneShotSpec(system_prompt="p"), harness=harness) is None
        with pytest.raises(OneShotError) as failure:
            run_one_shot_strict("q", OneShotSpec(system_prompt="p"), harness=harness)

        assert failure.value.kind == "error_result"
        assert failure.value.code == "not_logged_in"
        assert str(failure.value) == "error_result: not_logged_in"

    def test_an_assistant_message_that_carries_an_error_code_is_a_failure(self) -> None:
        message = AssistantMessage(content=[TextBlock(text=_LOGGED_OUT)], model="m", error="authentication_failed")
        harness = FakeHarness([message, result_message()])

        with pytest.raises(OneShotError) as failure:
            run_one_shot_strict("q", OneShotSpec(system_prompt="p"), harness=harness)

        assert failure.value.kind == "authentication_failed"
        assert failure.value.code == "not_logged_in"

    def test_a_backend_error_is_named_by_its_class(self) -> None:

        with pytest.raises(OneShotError) as failure:
            run_one_shot_strict("q", OneShotSpec(system_prompt="p"), harness=_RaisingHarness())

        assert failure.value.kind == "RuntimeError"
        assert failure.value.code == "unknown"

    @pytest.mark.parametrize(
        ("text", "code"),
        [
            ("Not logged in · Please run /login", "not_logged_in"),
            ("Rate limit reached for this window", "rate_limited"),
            ("The API is overloaded, try again later", "overloaded"),
            ("invalid_request: the prompt is too long", "invalid_request"),
            ("the child timed out", "timeout"),
            ("something nobody has seen before", "unknown"),
        ],
    )
    def test_the_reason_is_one_code_from_a_closed_set(self, text: str, code: str) -> None:
        harness = FakeHarness([assistant_text(text), result_message(is_error=True, result=text)])

        with pytest.raises(OneShotError) as failure:
            run_one_shot_strict("q", OneShotSpec(system_prompt="p"), harness=harness)

        assert failure.value.code == code

    def test_a_timeout_is_named_as_one(self) -> None:

        class BackendTimeout(TimeoutError):
            pass

        for timed_out in [TimeoutError(), BackendTimeout()]:
            with pytest.raises(TimeoutError) as failure:
                run_one_shot_strict(
                    "q", OneShotSpec(system_prompt="p"), harness=_FailingHarness(timed_out), child_env=dict
                )
            assert isinstance(failure.value, OneShotError)
            assert (failure.value.kind, failure.value.code) == (type(timed_out).__name__, "timeout")

    def test_nothing_secret_survives_in_the_exception_or_its_traceback(self) -> None:
        plain = "a-credential-with-no-recognisable-shape"
        shapes = [
            _TOKEN,
            plain,
            "_".join(["ghp", "x" * 36]),
            "_".join(["github", "pat", "y" * 40]),
            "-".join(["xoxb", "123456789012", "123456789012", "z" * 24]),
            ".".join(["eyJ" + "a" * 20, "b" * 20, "c" * 20]),
            "".join(["AKI", "A", "B" * 16]),
            "0123456789abcdef" * 4,
        ]
        raw = " ".join(shapes)

        def child_env() -> dict[str, str]:
            return {"ANTHROPIC_API_KEY": plain, "CLAUDE_CODE_OAUTH_TOKEN": _TOKEN}

        harnesses = [
            _FailingHarness(RuntimeError(f"child stderr: {raw}")),
            _CliHarness([assistant_text(raw), result_message(is_error=True, result=raw)]),
        ]

        for harness in harnesses:
            with pytest.raises(OneShotError) as failure:
                run_one_shot_strict("q", OneShotSpec(system_prompt="p"), harness=harness, child_env=child_env)

            error = failure.value
            rendered = "".join(traceback.format_exception(error)) + repr(error) + str(error) + repr(error.args)
            assert error.__cause__ is None
            assert error.__context__ is None
            assert not getattr(error, "__notes__", None)
            assert [secret for secret in shapes if secret in rendered] == []

    def test_a_failed_turn_is_logged_for_every_caller_without_the_secret(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        caplog.set_level(logging.WARNING)
        harness = FakeHarness([assistant_text("x"), result_message(is_error=True, result=f"{_LOGGED_OUT} {_TOKEN}")])

        assert run_one_shot("q", OneShotSpec(system_prompt="p"), harness=harness) is None

        assert "error_result: not_logged_in" in caplog.text
        assert _TOKEN not in caplog.text

    def test_a_refused_credential_still_raises_from_the_strict_seam(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("ANTHROPIC_BASE_URL", "https://gateway.example.invalid/v1")
        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", _TOKEN)
        monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)

        with pytest.raises(CredentialError):
            run_one_shot_strict("q", OneShotSpec(system_prompt="p"))
