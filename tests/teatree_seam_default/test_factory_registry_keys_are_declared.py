"""Every overlays-row key a default-overlay reader looks up is a declared default overlay setting, so the loader never warns on it."""

import ast
import importlib
import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from teatree.seam_default import registry
from teatree.seam_default.config import DefaultOverlayConfig
from teatree.seam_default.credentials import FACTORY_OVERLAY, factory_config
from tests._factory_owned import SRC_ROOT, instance_sources

_READERS = frozenset({registry.factory_registry_entry.__name__, registry.factory_registry_int.__name__})
_READERS_HOME = Path(registry.__file__).resolve()


def _read_keys() -> set[str]:
    keys: set[str] = set()
    for path in instance_sources():
        if path.resolve() == _READERS_HOME or "migrations" in path.parts:
            continue
        module = None
        for node in ast.walk(ast.parse(path.read_text())):
            if not (isinstance(node, ast.Call) and getattr(node.func, "id", None) in _READERS and node.args):
                continue
            argument = node.args[0]
            if isinstance(argument, ast.Constant):
                keys.add(str(argument.value))
                continue
            assert isinstance(argument, ast.Name), f"{path}: read the key through a module constant"
            module = module or importlib.import_module(
                ".".join(("teatree", *path.relative_to(SRC_ROOT).with_suffix("").parts))
            )
            keys.add(getattr(module, argument.id))
    return keys


def test_the_scan_finds_the_readers() -> None:
    assert {"owner_asks_loop_enabled", "self_maintained_repos"} <= _read_keys()


@pytest.mark.parametrize(
    "build", [lambda: DefaultOverlayConfig(overlay_name=FACTORY_OVERLAY), factory_config], ids=["overlay", "bound"]
)
@pytest.mark.parametrize("key", sorted(_read_keys()))
def test_the_loader_takes_the_key_without_a_warning(key: str, build: object, caplog: pytest.LogCaptureFixture) -> None:
    registry = SimpleNamespace(raw={"overlays": {FACTORY_OVERLAY: {key: True}}})
    with patch("teatree.config.load_config", return_value=registry), caplog.at_level(logging.WARNING):
        assert callable(build)
        build()

    assert not [record for record in caplog.records if key in record.getMessage()]


# The keys a deployed t3-teatree overlays entry holds, less the two migrations 0059 and 0063 remove.
_DEPLOYED_ENTRY = {
    "coordinator_watch_enabled": True,
    "exclude_labels": ["blocked"],
    "factory_instance_name": "kube-box",
    "factory_unmarked_owner": "an-admin",
    "frontend_repos": ["group/frontend"],
    "identity_aliases": [["an-admin", "an-admin-elsewhere"]],
    "messaging_backend": "slack",
    "owner_asks_loop_enabled": True,
    "protected_branches": ["main"],
    "self_maintained_repos": ["group/repo"],
    "slack_app_id": "an-app",
    "slack_dm_channel_id": "a-channel",
    "slack_scope_profile": "full",
    "slack_token_ref": "slack/bot",
    "slack_user_id": "a-user",
    "workspace_repos": ["group/repo"],
}
_BUILDS = pytest.mark.parametrize(
    "build", [lambda: DefaultOverlayConfig(overlay_name=FACTORY_OVERLAY), factory_config], ids=["overlay", "bound"]
)


def _build_with(entry: dict[str, object], build: object) -> None:
    registry = SimpleNamespace(raw={"overlays": {FACTORY_OVERLAY: entry}})
    with patch("teatree.config.load_config", return_value=registry):
        assert callable(build)
        build()


@_BUILDS
@pytest.mark.parametrize("self_maintained", [["group/repo"], "group/repo", [5]], ids=["list", "string", "number"])
def test_the_deployed_stored_entry_loads_without_a_warning_and_a_bad_reader_value_never_fails_the_load(
    self_maintained: object, build: object, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        _build_with({**_DEPLOYED_ENTRY, "self_maintained_repos": self_maintained}, build)

    assert not [record for record in caplog.records if "overlays registry" in record.getMessage()]


@_BUILDS
def test_a_stored_key_no_code_declares_warns_and_never_fails_the_load(
    build: object, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING):
        _build_with({**_DEPLOYED_ENTRY, "a_key_nothing_declares": 1}, build)

    assert [record for record in caplog.records if "a_key_nothing_declares" in record.getMessage()]
