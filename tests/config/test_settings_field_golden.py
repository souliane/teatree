# test-path: cross-cutting
"""The declared-key manifest pins every setting name across all families."""

import dataclasses
from pathlib import Path

from teatree.config import DERIVED_FIELDS, OVERLAY_OVERRIDABLE_SETTINGS, UserSettings
from teatree.config.known_settings import ALL_KNOWN_CONFIG_SETTINGS

_MANIFEST = Path(__file__).resolve().parents[2] / "src" / "teatree" / "config" / "declared_keys.txt"


def declared_manifest_keys() -> frozenset[str]:
    return frozenset(line for line in _MANIFEST.read_text(encoding="utf-8").splitlines() if line and " " not in line)


def test_manifest_matches_every_known_setting() -> None:
    assert declared_manifest_keys() == set(ALL_KNOWN_CONFIG_SETTINGS)


def test_user_fields_are_all_in_manifest() -> None:
    fields = {field.name for field in dataclasses.fields(UserSettings)} - DERIVED_FIELDS
    assert fields <= declared_manifest_keys()
    assert set(OVERLAY_OVERRIDABLE_SETTINGS) == fields
