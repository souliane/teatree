"""An installation that carries one overlay beside, or instead of, ``t3-teatree``.

The registry row is written to the control database ``load_config`` reads cold, so the calling test
requests the ``control_store`` fixture. Production loads overlays from installed entry points alone,
so a row's ``class`` becomes an entry point here and a row marked ``retired`` stands for an overlay
the installation does not carry.
"""

import contextlib
import os
import shutil
import subprocess
import tempfile
from collections.abc import Generator
from pathlib import Path
from unittest.mock import patch

from teatree.config import discovery
from teatree.config.control_database import URL_SETTING
from teatree.core import overlay_loader
from tests._control_store import provision_control_store
from tests._overlay_answer import answering_overlays, overlay_entry_point
from tests.teatree_core.gates._two_overlay_registry import SIBLING_OVERLAY, SiblingOverlay

CORE_OVERLAY = "t3-teatree"
SUCCESSOR_OVERLAY = SIBLING_OVERLAY
_GIT = shutil.which("git") or "git"
SUCCESSOR_ENTRY = {"class": "tests.teatree_core.gates._two_overlay_registry:SiblingOverlay"}


@contextlib.contextmanager
def seeded_overlay_registry(registry: dict[str, dict[str, object]]) -> Generator[Path]:
    """Seed *registry* as the cold ``overlays`` row and run from a cwd with no ``manage.py``."""
    store = provision_control_store()
    with tempfile.TemporaryDirectory() as tmp, contextlib.ExitStack() as stack:
        store.set_setting("overlays", registry)
        stack.callback(store.execute, "DELETE FROM teatree_config_setting WHERE scope = '' AND key = 'overlays'")
        stack.enter_context(patch.dict(os.environ, {URL_SETTING: store.url}))
        stack.enter_context(contextlib.chdir(tmp))
        uninstalled = {name for name, row in registry.items() if row.get("retired") is True}
        carried = [
            overlay_entry_point(name, str(row["class"]))
            for name, row in registry.items()
            if "class" in row and name not in uninstalled
        ]
        kept = [ep for ep in discovery.overlay_entry_points() if ep.name not in uninstalled]
        stack.enter_context(answering_overlays(*kept, *carried))
        overlay_loader.reset_overlay_cache()
        try:
            yield Path(tmp)
        finally:
            overlay_loader.reset_overlay_cache()


def successor_registered_core_retired() -> contextlib.AbstractContextManager[Path]:
    return seeded_overlay_registry({SUCCESSOR_OVERLAY: SUCCESSOR_ENTRY, CORE_OVERLAY: {"retired": True}})


class OwnerOverlay(SiblingOverlay):
    def get_repos(self) -> list[str]:
        return [OWNED_CHECKOUT_SLUG]


OWNER_OVERLAY = "zz-owner"
OWNED_CHECKOUT_SLUG = "acme/core-fork"
OWNER_ENTRY = {"class": "tests.teatree_core.gates._retired_core_registry:OwnerOverlay"}


def owner_registered_core_retired() -> contextlib.AbstractContextManager[Path]:
    return seeded_overlay_registry({OWNER_OVERLAY: OWNER_ENTRY, CORE_OVERLAY: {"retired": True}})


@contextlib.contextmanager
def core_checkout_with_remote(url: str = "") -> Generator[Path]:
    """Point ``paths.teatree_source_root`` at a throwaway git checkout whose ``origin`` is *url* (none when blank)."""
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run([_GIT, "init", "-q", "-b", "main", tmp], check=True)
        if url:
            subprocess.run([_GIT, "-C", tmp, "remote", "add", "origin", url], check=True)
        with patch("teatree.paths.teatree_source_root", return_value=Path(tmp)):
            yield Path(tmp)
