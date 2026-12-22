"""Expose the shared prompt reader to hooks launched from the plugin directory."""

import sys

if __package__:
    from hooks.scripts.teatree_src import teatree_src_on_path
else:
    from teatree_src import teatree_src_on_path

with teatree_src_on_path():
    from teatree.hooks.ambient_context import AMBIENT_STRIP_MAX_CHARS as _AMBIENT_STRIP_MAX_CHARS
    from teatree.hooks.ambient_context import strip_ambient_context

sys.modules.setdefault("skill_loader_input", sys.modules[__name__])
sys.modules.setdefault("hooks.scripts.skill_loader_input", sys.modules[__name__])

__all__ = ["_AMBIENT_STRIP_MAX_CHARS", "strip_ambient_context"]
