"""Portable repo-quality hooks: the gates that operate on ``git diff --cached`` in the current working directory.

Teatree's gate scripts under ``scripts/hooks/`` are thin shims over the sibling modules
here (Python) and ``refuse-main-clone-commit.sh`` (shell), so a non-editable install
carries the same single copy of each gate. Another repository runs them through
``t3 hook run <name>``; the registry and resolver live in :mod:`teatree.hooks.portable._resolver`.
"""

from teatree.hooks.portable._resolver import (
    PORTABLE_HOOKS,
    PortableHook,
    UnknownHookError,
    available_hook_names,
    run_hook,
)

__all__ = [
    "PORTABLE_HOOKS",
    "PortableHook",
    "UnknownHookError",
    "available_hook_names",
    "run_hook",
]
