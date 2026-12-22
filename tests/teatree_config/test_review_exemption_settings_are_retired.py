"""``config_setting set`` refuses the two review-exemption settings, naming that they are retired."""

import pytest
from django.core.management import call_command

_RETIRED = ("review_exempt_repos", "review_exempt_repos_count_toward_group_readiness")


@pytest.mark.parametrize("key", _RETIRED)
def test_set_of_a_review_exemption_key_exits_2_naming_it_retired(key: str, capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as exit_info:
        call_command("config_setting", "set", key, "true")

    assert exit_info.value.code == 2
    assert "retired" in capsys.readouterr().err
