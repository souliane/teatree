"""Cold-safe classification of values that must never enter an audit record."""

from teatree.config.value_visibility import MASKED, withholds_value


def test_secret_setting_values_are_withheld() -> None:
    assert withholds_value("slack_token_ref", "private")
    assert MASKED == "***"


def test_ordinary_setting_values_are_readable() -> None:
    assert not withholds_value("provision_max_concurrency", 4)
