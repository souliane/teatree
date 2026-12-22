"""``config_setting set`` refuses every retired key, naming that it is retired."""

import pytest
from django.core.management import call_command

from teatree.config.known_settings import RETIRED_CONFIG_SETTINGS


@pytest.mark.parametrize("key", sorted(RETIRED_CONFIG_SETTINGS))
def test_set_of_a_retired_key_exits_2_naming_why(key: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        call_command("config_setting", "set", key, "true")

    assert exit_info.value.code == 2
    assert f"retired: {RETIRED_CONFIG_SETTINGS[key].removeprefix('retired: ')}" in capsys.readouterr().err
