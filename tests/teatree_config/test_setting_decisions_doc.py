import importlib
import re
import tomllib
from pathlib import Path

from django.test import TestCase

from teatree.config.cold_defaults import DEFAULTS_TOML, flatten_settings_table
from teatree.config.defaults_snapshot import default_category_keys
from teatree.config.known_settings import ALL_KNOWN_CONFIG_SETTINGS
from teatree.config.overlay_code_defaults import PROMOTED_OVERLAY_CODE_DEFAULT_KEYS
from teatree.config.resolution import effective_default
from teatree.core.config_interchange.migration import export_db_to_toml
from teatree.core.models import ConfigSetting

_DOC = Path(__file__).resolve().parents[2] / "docs" / "setting-decisions.md"
_EXCEPTIONS_HEADING = "## Settings the defaults file does not carry"
_FIRST_CELL = re.compile(r"^\| ([^|]+) \|", re.MULTILINE)
_KEY = re.compile(r"`([a-z][a-z0-9_]*)`")


def _first_cell_keys(section: str) -> set[str]:
    return {key for cell in _FIRST_CELL.findall(section) for key in _KEY.findall(cell)}


def _documented_exceptions() -> set[str]:
    return _first_cell_keys(_DOC.read_text(encoding="utf-8").split(_EXCEPTIONS_HEADING, 1)[1])


def _shipped_file_settings() -> dict[str, object]:
    return flatten_settings_table(tomllib.loads(DEFAULTS_TOML.read_text(encoding="utf-8"))["teatree"])


def test_the_documented_exceptions_are_exactly_the_registry_minus_the_shipped_file() -> None:
    registry = set(ALL_KNOWN_CONFIG_SETTINGS)
    undocumented = registry - set(_shipped_file_settings()) - _documented_exceptions()
    stale = _documented_exceptions() - (registry - set(_shipped_file_settings()))
    assert (sorted(undocumented), sorted(stale)) == ([], [])


def test_every_overlay_constant_equals_the_shipped_value() -> None:
    constants = importlib.import_module("teatree.seam_default.overlay_settings")
    declared = {
        key: getattr(constants, key.upper())
        for key in PROMOTED_OVERLAY_CODE_DEFAULT_KEYS
        if hasattr(constants, key.upper())
    }
    assert declared
    assert {key: value for key, value in declared.items() if value != effective_default(key)} == {}


def test_the_shipped_file_carries_every_default_category_setting() -> None:
    assert set(_shipped_file_settings()) == set(default_category_keys())


def test_every_key_the_document_names_is_a_declared_setting() -> None:
    named = _first_cell_keys(_DOC.read_text(encoding="utf-8"))
    assert sorted(named - set(ALL_KNOWN_CONFIG_SETTINGS)) == []


class TestTheFullExportOfAnAllDefaultBox(TestCase):
    def setUp(self) -> None:
        ConfigSetting.objects.all().delete()

    def test_says_what_the_shipped_file_says_for_every_setting_not_documented_as_an_exception(self) -> None:
        exported = flatten_settings_table(tomllib.loads(export_db_to_toml(include_defaults=True).toml)["teatree"])
        assert exported == _shipped_file_settings()
        assert set(exported) | _documented_exceptions() == set(ALL_KNOWN_CONFIG_SETTINGS)
