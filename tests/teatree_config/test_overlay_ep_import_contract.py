"""Twin of ``tests/teatree_core/test_overlay_ep_import_pre_django.py``.

The overlay entry-point import contract: every overlay module discovery names
(the built-in ``t3-teatree`` overlay) must import in
a fresh interpreter before ``django.setup()``, in both pre-setup states, and the
``t3`` CLI must assemble under the exported-settings state that killed it
(AppRegistryNotReady via a module-level ORM import; fixed by the import-timing
contract in docs/blueprint/agent-guide-runtime.md § Instance configuration).
"""

import json
import os
import subprocess
import sys

import pytest

from teatree.config.discovery import BUILT_IN_OVERLAY, overlay_entry_points
from tests._sdk_free_setup import SETUP_WITHOUT_THE_SDK

OVERLAY_MODULE = BUILT_IN_OVERLAY.module


def _entry_point_modules() -> list[str]:
    return sorted({ep.module for ep in overlay_entry_points()})


def _pre_setup_env(**overrides: str) -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k != "DJANGO_SETTINGS_MODULE"}
    env.update(overrides)
    return env


def _run_in_subprocess(code: str, env: dict[str, str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
        env=env,
    )


@pytest.mark.integration
class TestOverlayEntryPointImportPreDjangoSetup:
    def test_every_entry_point_module_imports_without_django_settings(self) -> None:
        modules = _entry_point_modules()
        assert OVERLAY_MODULE in modules, "overlay discovery must name the built-in overlay"
        for module in modules:
            result = _run_in_subprocess(f"import {module}", _pre_setup_env())
            assert result.returncode == 0, f"{module} is not import-safe pre-django.setup():\n{result.stderr}"

    def test_every_entry_point_module_imports_with_settings_exported_but_apps_unpopulated(self) -> None:
        for module in _entry_point_modules():
            result = _run_in_subprocess(f"import {module}", _pre_setup_env(DJANGO_SETTINGS_MODULE="teatree.settings"))
            assert result.returncode == 0, f"{module} crashes when DJANGO_SETTINGS_MODULE is exported:\n{result.stderr}"


@pytest.mark.integration
class TestCliAssemblyPreDjangoSetup:
    def test_cli_assembles_with_settings_exported_but_apps_unpopulated(self) -> None:
        driver = "import sys\nfrom teatree.cli import main\nsys.argv = ['t3', '--help']\nmain()\n"
        result = _run_in_subprocess(driver, _pre_setup_env(DJANGO_SETTINGS_MODULE="teatree.settings"))
        assert result.returncode == 0, result.stderr


MCP_TOOL_MODULES = ("mcp", "teatree.seam_default.mcp_tools", "teatree.notion_snapshot.capture")
DISCOVER_OVERLAYS = "from teatree.core.overlay_loader import get_all_overlays\nget_all_overlays()"


def _loaded_after(code: str, **env: str) -> list[str]:
    watched = (OVERLAY_MODULE, *MCP_TOOL_MODULES)
    driver = (
        f"import json\nimport django\n{SETUP_WITHOUT_THE_SDK}{code}\n"
        f"print(json.dumps([m for m in {watched!r} if m in sys.modules]))"
    )
    result = _run_in_subprocess(driver, _pre_setup_env(**env))
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.splitlines()[-1])


@pytest.mark.integration
class TestMcpToolsLoadOnlyWhenTheServerAsksForThem:
    def test_overlay_discovery_does_not_import_the_mcp_tools(self) -> None:
        assert _loaded_after(DISCOVER_OVERLAYS, DJANGO_SETTINGS_MODULE="teatree.settings") == [OVERLAY_MODULE]

    def test_the_overlay_tool_group_imports_them_when_asked(self) -> None:
        code = f"from {OVERLAY_MODULE} import {BUILT_IN_OVERLAY.attr}\n{BUILT_IN_OVERLAY.attr}().mcp_tool_group()"
        assert _loaded_after(code, DJANGO_SETTINGS_MODULE="teatree.settings") == [OVERLAY_MODULE, *MCP_TOOL_MODULES]


@pytest.mark.integration
class TestDjangoSetupLeavesTheCliUnloaded:
    def test_setup_does_not_import_the_teatree_cli(self) -> None:
        driver = f"import json\nimport django\n{SETUP_WITHOUT_THE_SDK}print(json.dumps('teatree.cli' in sys.modules))"
        result = _run_in_subprocess(driver, _pre_setup_env(DJANGO_SETTINGS_MODULE="teatree.settings"))

        assert result.returncode == 0, result.stderr
        assert json.loads(result.stdout.splitlines()[-1]) is False
