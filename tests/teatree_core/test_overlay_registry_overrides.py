"""A registry row sets the overlay settings the config declares, and nothing else."""

import ast
import logging
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from django.core.exceptions import ImproperlyConfigured

from teatree.core.overlay import OverlayConfig

_SRC = Path(__file__).resolve().parents[2] / "src" / "teatree"


def _config_with_registry_row(row: dict[str, object]) -> OverlayConfig:
    with patch("teatree.config.load_config", return_value=SimpleNamespace(raw={"overlays": {"acme": row}})):
        return OverlayConfig(overlay_name="acme")


def test_a_declared_setting_is_applied() -> None:
    config = _config_with_registry_row({"gitlab_url": "https://git.example.test/api/v4"})

    assert config.gitlab_url == "https://git.example.test/api/v4"


def test_an_overlay_field_keeps_its_registry_value_though_the_global_setting_of_that_name_is_retired() -> None:
    config = _config_with_registry_row({"slack_user_id": "U0OWNER"})

    assert config.slack_user_id == "U0OWNER"


def test_a_setting_the_settings_module_declares_is_applied() -> None:
    module = types.ModuleType("_registry_override_settings")
    module.__dict__["MODULE_ONLY_SETTING"] = "from-module"
    row = {"module_only_setting": "from-registry"}

    with (
        patch.dict(sys.modules, {module.__name__: module}),
        patch("teatree.config.load_config", return_value=SimpleNamespace(raw={"overlays": {"acme": row}})),
    ):
        config = OverlayConfig(settings_module=module.__name__, overlay_name="acme")

    assert config.module_only_setting == "from-registry"


def test_an_unknown_key_is_ignored_with_a_warning(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.WARNING, logger="teatree.core.overlay"):
        config = _config_with_registry_row({"made_up_setting": "x"})

    assert not hasattr(config, "made_up_setting")
    assert "made_up_setting" in caplog.text


def test_a_value_of_the_wrong_type_is_refused_naming_the_overlay_and_the_setting() -> None:
    with pytest.raises(ImproperlyConfigured, match=r"'acme'.*'stale_threshold_days'"):
        _config_with_registry_row({"stale_threshold_days": "soon"})


def test_a_private_name_is_ignored() -> None:
    config = _config_with_registry_row({"_pass_key_scope": "other", "_secret_pass_keys": {"gitlab_token": "x/y"}})

    assert config._pass_key_scope == "acme"
    assert config.declared_credentials() == frozenset()


def test_a_method_name_is_ignored() -> None:
    config = _config_with_registry_row({"get_gitlab_token": "not-callable", "resolve_pass_key": 1})

    assert callable(config.get_gitlab_token)
    assert callable(config.resolve_pass_key)


def test_only_one_function_applies_registry_rows_to_an_object() -> None:
    appliers: list[str] = []
    for path in sorted(_SRC.rglob("*.py")):
        for function in ast.walk(ast.parse(path.read_text())):
            if not isinstance(function, ast.FunctionDef | ast.AsyncFunctionDef):
                continue
            reads_registry = any(
                isinstance(node, ast.Constant) and node.value == "overlays" for node in ast.walk(function)
            )
            sets_attribute = any(
                isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "setattr"
                for node in ast.walk(function)
            )
            if reads_registry and sets_attribute:
                appliers.append(f"{path.relative_to(_SRC)}::{function.name}")

    assert appliers == ["core/overlay.py::apply_toml_overrides"]
