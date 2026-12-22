"""A retired setting is one RETIRED manifest line and one refusal reason, and the two never drift apart."""

from teatree.config.cold_defaults import DEFAULTS_TOML
from teatree.config.known_settings import ALL_KNOWN_CONFIG_SETTINGS, RETIRED_CONFIG_SETTINGS

MANIFEST = DEFAULTS_TOML.with_name("declared_keys.txt")


def manifest_retired_keys(manifest: str) -> set[str]:
    return {line.removeprefix("RETIRED ") for line in manifest.splitlines() if line.startswith("RETIRED ")}


def keys_without_a_pair(manifest: str, reasons: dict[str, str]) -> set[str]:
    return manifest_retired_keys(manifest) ^ set(reasons)


def test_every_retired_line_has_its_reason_and_every_reason_its_line() -> None:
    assert keys_without_a_pair(MANIFEST.read_text(encoding="utf-8"), RETIRED_CONFIG_SETTINGS) == set()


def test_a_retired_line_without_a_reason_is_reported() -> None:
    assert keys_without_a_pair("RETIRED old_key\n", {}) == {"old_key"}


def test_a_reason_without_a_retired_line_is_reported() -> None:
    assert keys_without_a_pair("", {"old_key": "retired: gone"}) == {"old_key"}


def test_a_retired_key_is_never_a_live_setting_and_says_why() -> None:
    assert set(RETIRED_CONFIG_SETTINGS) & set(ALL_KNOWN_CONFIG_SETTINGS) == set()
    assert [key for key, reason in RETIRED_CONFIG_SETTINGS.items() if not reason.startswith("retired:")] == []
