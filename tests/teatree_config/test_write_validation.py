"""The shared write-path validator every config write surface routes through."""

import re

import pytest

from teatree.config.known_settings import RETIRED_CONFIG_SETTINGS
from teatree.config.write_validation import ConfigWriteError, validate_config_write


class TestValidateConfigWrite:
    def test_returns_the_canonical_coerced_value(self) -> None:
        # An upper-case enum canonicalises, a numeric string coerces to int.
        assert validate_config_write("agent_harness_provider", "API_KEY") == "api_key"
        assert validate_config_write("provision_max_concurrency", "5") == 5

    def test_real_bool_round_trips(self) -> None:
        assert validate_config_write("worker_quiescing", raw=True) is True

    def test_quoted_bool_string_is_rejected(self) -> None:
        # bool("false") == True would silently enable an opt-in setting — must raise.
        with pytest.raises(ConfigWriteError):
            validate_config_write("worker_quiescing", "false")

    def test_scalar_for_a_list_setting_is_rejected(self) -> None:
        with pytest.raises(ConfigWriteError):
            validate_config_write("review_skill_alternates", raw=True)

    def test_error_message_carries_the_parser_reason(self) -> None:
        with pytest.raises(ConfigWriteError, match="bool"):
            validate_config_write("worker_quiescing", 1)

    def test_config_write_error_is_a_value_error(self) -> None:
        assert issubclass(ConfigWriteError, ValueError)

    def test_unknown_key_is_refused_by_the_shared_write_seam(self) -> None:
        with pytest.raises(ConfigWriteError, match="unknown config key: unregistered_setting"):
            validate_config_write("unregistered_setting", 1)

    def test_retired_key_explains_why_it_has_no_setting(self) -> None:
        with pytest.raises(ConfigWriteError, match=re.escape(RETIRED_CONFIG_SETTINGS["branch_prefix"])):
            validate_config_write("branch_prefix", "ac")
