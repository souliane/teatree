"""The admin card channel helpers of the core suite, loaded from their one home ``tests/_owner_channel.py``.

The overlay suite's pythonpath does not reach ``tests/``, so the module is loaded by its path, as ``lifecycle_kit``
loads the core fake clock: one definition of where an admin card goes in a test, never a second copy here.
"""

import importlib.util
from pathlib import Path
from types import ModuleType


def _owner_channel() -> ModuleType:
    path = Path(__file__).parents[1] / "tests" / "_owner_channel.py"
    spec = importlib.util.spec_from_file_location("core_owner_channel", path)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_core = _owner_channel()

ADMIN_CHANNEL: str = _core.ADMIN_CHANNEL
admin_channel_set = _core.admin_channel_set
colleague_routed = _core.colleague_routed
