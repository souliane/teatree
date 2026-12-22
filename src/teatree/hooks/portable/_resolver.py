"""Registry and resolver for the portable repo-quality hooks ``t3 hook run`` serves.

Each name maps to a :class:`PortableHook`: a Python hook exposes ``main() -> int`` and runs in-process, the shell
hook runs as a subprocess, and the exit code passes through unchanged. A name outside the registry, including the
repository's own generators and sync checks, is refused with the list of portable names.
"""

import importlib
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from importlib.resources import as_file, files
from typing import Literal

from teatree.utils.run import run_streamed

__all__ = [
    "PORTABLE_HOOKS",
    "PortableHook",
    "UnknownHookError",
    "available_hook_names",
    "run_hook",
]


@dataclass(frozen=True)
class PortableHook:
    """One consumable gate: ``target`` is a dotted module (``python``) or a script in this package (``shell``)."""

    name: str
    summary: str
    kind: Literal["python", "shell"]
    target: str


_PACKAGE = "teatree.hooks.portable"

PORTABLE_HOOKS: dict[str, PortableHook] = {
    hook.name: hook
    for hook in (
        PortableHook(
            "check_module_health",
            "Module-level architectural health ratchet (LOC / function caps).",
            "python",
            f"{_PACKAGE}.check_module_health",
        ),
        PortableHook(
            "check_no_silent_skip",
            "Ban unconditionally-disabled tests (skip / skipif(True)).",
            "python",
            f"{_PACKAGE}.check_no_silent_skip",
        ),
        PortableHook(
            "check_broad_except",
            "A broad-except handler must be observable, never fail open.",
            "python",
            f"{_PACKAGE}.check_broad_except",
        ),
        PortableHook(
            "check_test_shape",
            "Report-first test-shape check (integration/E2E ratio, duplicate shape).",
            "python",
            f"{_PACKAGE}.check_test_shape",
        ),
        PortableHook(
            "check_test_path_mirror",
            "Test files mirror their src/<pkg>/... module path (forward-guard).",
            "python",
            f"{_PACKAGE}.check_test_path_mirror",
        ),
        PortableHook(
            "check_pr_body_stray",
            "Refuse a hand-named PR/MR body scratch file staged inside the worktree.",
            "python",
            f"{_PACKAGE}.check_pr_body_stray",
        ),
        PortableHook(
            "refuse-main-clone-commit",
            "Worktree-first: refuse commits made in the main clone.",
            "shell",
            "refuse-main-clone-commit.sh",
        ),
    )
}


class UnknownHookError(KeyError):
    """Raised when a name is not a packaged portable hook."""


def available_hook_names() -> list[str]:
    return list(PORTABLE_HOOKS)


def _run_python(target: str, args: Sequence[str]) -> int:
    # The hooks read ``sys.argv`` (``check_module_health`` takes ``--from-ref``); the caller's argv is restored after.
    module = importlib.import_module(target)
    saved = sys.argv
    sys.argv = [target.rsplit(".", 1)[-1], *args]
    try:
        result = module.main()
    finally:
        sys.argv = saved
    return int(result or 0)


def _run_shell(filename: str, args: Sequence[str]) -> int:
    # ``as_file`` puts the script on disk for an editable checkout and a wheel install alike.
    with as_file(files(_PACKAGE).joinpath(filename)) as path:
        return run_streamed([str(path), *args], check=False)


def run_hook(name: str, args: Sequence[str] = ()) -> int:
    """Run the portable hook ``name`` and return its exit code; :class:`UnknownHookError` for any other name."""
    hook = PORTABLE_HOOKS.get(name)
    if hook is None:
        raise UnknownHookError(name)
    if hook.kind == "python":
        return _run_python(hook.target, args)
    return _run_shell(hook.target, args)
