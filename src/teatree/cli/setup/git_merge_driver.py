"""Register the ``generated`` git merge driver in a checkout whose ``.gitattributes`` names it.

``.gitattributes`` only names a driver; its command lives in the checkout's own ``.git/config``. Registering it
makes a merge of a generated page carry the driver's regeneration advisory. The merge result is the same either
way (the driver merges as text, as git would), so a failure only costs the advisory and degrades to a ``WARN`` line.
"""

from pathlib import Path

from teatree.paths import teatree_source_root
from teatree.utils.run import CommandFailedError, run_allowed_to_fail

DRIVER = "generated"
DRIVER_SCRIPT = Path("scripts/hooks/git_merge_generated.py")
_ATTRIBUTE = f"merge={DRIVER}"


def declares_driver(checkout: Path) -> bool:
    attributes = checkout / ".gitattributes"
    return attributes.is_file() and _ATTRIBUTE in attributes.read_text(encoding="utf-8")


def driver_command(checkout: Path) -> str:
    # git runs a driver from the top of the work tree, so a checkout carrying the script names it relatively.
    script = DRIVER_SCRIPT if (checkout / DRIVER_SCRIPT).is_file() else teatree_source_root() / DRIVER_SCRIPT
    return f"uv run python {script} %O %A %B %P"


def install_merge_driver(checkout: Path) -> str:
    settings = (
        (f"merge.{DRIVER}.name", "merge a generated doc as text and ask for a regeneration"),
        (f"merge.{DRIVER}.driver", driver_command(checkout)),
    )
    try:
        for key, value in settings:
            run_allowed_to_fail(["git", "-C", str(checkout), "config", key, value])
    except (OSError, CommandFailedError) as exc:
        return f"WARN  {checkout}: could not register the generated-docs merge driver ({exc})."
    return f"OK    {checkout}: registered the generated-docs merge driver."
