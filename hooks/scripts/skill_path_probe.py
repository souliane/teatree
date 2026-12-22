"""Filesystem probe for a skill path, safe to run on a name the hook did not choose.

Used by the skill-loading gate and by the tracker of loaded skills.
"""

import os
from collections.abc import Callable
from pathlib import Path


def is_file_safe(path: Path) -> bool:
    """``path.is_file()`` that returns ``False`` instead of raising ``OSError``.

    A 255+ byte path segment makes ``is_file`` raise ``OSError`` ("File name too
    long"), and the names probed here come from ``<session>.pending``, which no
    gate authored. Degrading to "absent" makes such a name unresolvable — which
    the skill-loading gate already fails OPEN on — instead of propagating.
    """
    try:
        return path.is_file()
    except OSError:
        return False


def skill_search_dirs() -> list[Path]:
    """Directories scanned to build the trigger index for closure resolution.

    ``T3_SKILL_SEARCH_DIRS`` (os.pathsep-separated) overrides the defaults —
    used by tests to point at a fixture skill tree. Otherwise: the plugin's
    own ``skills/`` directory plus the agent skill install locations.
    """
    override = os.environ.get("T3_SKILL_SEARCH_DIRS", "")
    if override:
        return [Path(d) for d in override.split(os.pathsep) if d]

    home = os.environ.get("HOME", "")
    candidates = [
        Path(__file__).resolve().parents[2] / "skills",
        Path(home) / ".agents" / "skills",
        Path(home) / ".claude" / "skills",
    ]
    return [d for d in candidates if d.is_dir()]


def skill_read_from_file(data: dict, resolves: Callable[[str], bool]) -> str:
    """The skill whose ``skills/<name>/SKILL.md`` a ``Read`` opened, from any checkout, when that skill exists.

    A session with no ``Skill`` tool loads a skill by reading its file; this is how the gate learns it did.
    """
    if data.get("tool_name") != "Read":
        return ""
    path = Path(str(data.get("tool_input", {}).get("file_path", "")))
    if path.name != "SKILL.md" or path.parent.parent.name != "skills":
        return ""
    name = path.parent.name
    return name if resolves(name) else ""
