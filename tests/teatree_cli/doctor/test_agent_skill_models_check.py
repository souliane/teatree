"""``_check_agent_skill_models`` — the `t3 doctor` agent-config gate.

An invalid ``agent_skill_models`` value is a hard FAIL surfaced loudly (the parser
raises); an unrecognised model in an ``agent_skill_models`` floor is a WARN (it
ranks most-capable, so not fatal, but likely a typo). An absent or all-valid config
is silently OK. The settings are DB-home, read via the pre-Django ``cold_reader``,
so tests seed the ``control_store`` fixture, which the reader reaches through ``FACTORY_CONTROL_DB_URL``.
"""

import pytest

from teatree.cli.doctor.checks_session import _check_agent_skill_models
from tests._control_store import ControlStore


def _seed(control_store: ControlStore, **settings: object) -> None:
    control_store.set_settings(settings)


class TestAgentSessionPinsCheck:
    def test_absent_config_is_ok_silent(self, capsys: pytest.CaptureFixture[str]) -> None:
        assert _check_agent_skill_models() is True
        assert capsys.readouterr().out == ""

    def test_all_valid_is_ok_silent(self, control_store: ControlStore, capsys: pytest.CaptureFixture[str]) -> None:
        _seed(control_store, agent_skill_models={"code-review": [{"floor": "opus"}]})
        assert _check_agent_skill_models() is True
        assert capsys.readouterr().out == ""

    def test_an_invalid_skill_models_value_is_a_hard_fail(
        self, control_store: ControlStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _seed(control_store, agent_skill_models={"code-review": "opus"})
        assert _check_agent_skill_models() is False
        out = capsys.readouterr().out
        assert "FAIL" in out
        assert "agent_skill_models" in out

    def test_unknown_skill_floor_model_warns(
        self, control_store: ControlStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # A floor naming no known tier substring — a real typo, no substring match.
        _seed(control_store, agent_skill_models={"code-review": [{"floor": "opsu"}]})
        assert _check_agent_skill_models() is True
        out = capsys.readouterr().out
        assert "WARN" in out
        assert "opsu" in out
        assert "code-review" in out

    def test_tier_substring_superstring_is_not_warned(
        self, control_store: ControlStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # A superstring that contains a known tier (e.g. a dated id) is fine —
        # the system resolves it to that tier by substring, so no false typo WARN.
        _seed(control_store, agent_skill_models={"c": [{"floor": "sonnet-4-6"}]})
        assert _check_agent_skill_models() is True
        assert capsys.readouterr().out == ""

    def test_known_tiers_do_not_warn(self, control_store: ControlStore, capsys: pytest.CaptureFixture[str]) -> None:
        _seed(
            control_store,
            agent_skill_models={"a": [{"floor": "haiku"}], "b": [{"floor": "sonnet"}], "c": [{"floor": "opus"}]},
        )
        assert _check_agent_skill_models() is True
        assert capsys.readouterr().out == ""

    def test_dated_full_id_does_not_warn(self, control_store: ControlStore, capsys: pytest.CaptureFixture[str]) -> None:
        # A dated full id whose tier substring is recognised is fine.
        _seed(control_store, agent_skill_models={"c": [{"floor": "claude-opus-4-9"}]})
        assert _check_agent_skill_models() is True
        assert capsys.readouterr().out == ""

    def test_abstract_tier_name_does_not_warn(
        self, control_store: ControlStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # F4: an abstract tier (frontier) is the redesign's canonical vocabulary —
        # it must not be flagged as a typo just because it isn't a pricing family.
        _seed(control_store, agent_skill_models={"a": [{"floor": "frontier"}], "code-review": [{"floor": "cheap"}]})
        assert _check_agent_skill_models() is True
        assert capsys.readouterr().out == ""

    def test_provider_prefixed_id_does_not_warn(
        self, control_store: ControlStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # F4: a deliberate provider-native pin (carries a '/') is a non-Claude
        # choice, never a typo.
        _seed(control_store, agent_skill_models={"c": [{"floor": "deepseek/deepseek-v4-pro"}]})
        assert _check_agent_skill_models() is True
        assert capsys.readouterr().out == ""

    def test_ordered_harness_routes_are_validated_without_treating_provider_models_as_claude(
        self, control_store: ControlStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        _seed(
            control_store,
            agent_skill_models={
                "code": [
                    {"harness": "codex_app_server", "model": "gpt-5.6-codex", "tier": "frontier"},
                    {"harness": "claude_sdk", "model": "opus"},
                ]
            },
        )
        assert _check_agent_skill_models() is True
        assert capsys.readouterr().out == ""

    def test_operator_tier_model_override_value_does_not_warn(
        self, control_store: ControlStore, capsys: pytest.CaptureFixture[str]
    ) -> None:
        # F4: a bare id the operator themselves configured as a tier-model
        # override is intentional — the doctor trusts their own vocabulary.
        _seed(
            control_store, agent_tier_models={"frontier": "custom-x"}, agent_skill_models={"c": [{"floor": "custom-x"}]}
        )
        assert _check_agent_skill_models() is True
        assert capsys.readouterr().out == ""
