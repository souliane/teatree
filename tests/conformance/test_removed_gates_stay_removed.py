"""The authoring, brief-anchor and owner-message capture gates and the heavy-Bash refusal were removed by decision.

A hook script, a router handler, a setting or an escape id under one of these names coming back is a
gate re-armed nobody asked for, so each name is written out here.
"""

from pathlib import Path

import pytest

import hooks.scripts.hook_router as router
from teatree.config.known_settings import ALL_KNOWN_CONFIG_SETTINGS
from teatree.hooks.gate_escape import KNOWN_GATES

_REPO = Path(__file__).resolve().parents[2]
REMOVED_FILES = (
    "hooks/scripts/headless_authoring_gate.py",
    "hooks/scripts/brief_anchor_gate.py",
    "src/teatree/hooks/brief_anchor_scanner.py",
    "scripts/hooks/owner_ask_capture.py",
    "scripts/hooks/owner_ask_flush.py",
    "scripts/hooks/owner_ask_outbox.py",
    "scripts/hooks/owner_ask_reader.py",
    "scripts/hooks/owner_ask_render.py",
    "scripts/hooks/owner_ask_start.py",
    "scripts/hooks/owner_ask_stop.py",
    "scripts/hooks/owner_ask_subagent_stop.py",
    "scripts/hooks/owner_ask_sync.py",
    "src/teatree/owner_asks/outbox.py",
    "src/teatree/owner_asks/mac_sync.py",
)
REMOVED_HANDLERS = ("handle_block_interactive_authoring", "handle_brief_anchor_lint")
REMOVED_SETTINGS = (
    "headless_authoring_gate_enabled",
    "brief_anchor_gate_enabled",
    "orchestrator_bash_gate_enabled",
    "owner_ask_capture_gate_enabled",
)
REMOVED_ESCAPE_IDS = ("headless_authoring", "brief_anchor", "orchestrator_bash", "owner_ask_capture")


@pytest.mark.parametrize("relative", REMOVED_FILES)
def test_the_gate_module_is_gone(relative: str) -> None:
    assert not (_REPO / relative).exists()


@pytest.mark.parametrize("name", REMOVED_HANDLERS)
def test_the_router_registers_no_such_handler(name: str) -> None:
    registered = {handler.__name__ for handlers in router._HANDLERS.values() for handler in handlers}
    assert name not in registered
    assert not hasattr(router, name)


@pytest.mark.parametrize("key", REMOVED_SETTINGS)
def test_the_kill_switch_is_retired(key: str) -> None:
    assert key not in ALL_KNOWN_CONFIG_SETTINGS
    manifest = (_REPO / "src" / "teatree" / "config" / "declared_keys.txt").read_text(encoding="utf-8").splitlines()
    assert f"RETIRED {key}" in manifest


@pytest.mark.parametrize("gate_id", REMOVED_ESCAPE_IDS)
def test_no_escape_is_accepted_for_the_removed_gate(gate_id: str) -> None:
    assert gate_id not in KNOWN_GATES
