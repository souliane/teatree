"""The ``git`` config pins every stdlib-only hook probe passes.

They mirror ``teatree.utils.git_containment.control_plane.Pins`` for a verb that fires no gate hook.
"""

import shutil

GIT_PINS: tuple[str, ...] = ("-c", "core.fsmonitor=false", "-c", "core.hooksPath=/dev/null")


def git_executable() -> str:
    path = shutil.which("git")
    if path is None:
        message = "git executable unavailable"
        raise FileNotFoundError(message)
    return path
