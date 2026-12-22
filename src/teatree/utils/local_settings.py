"""Files that hold one machine's own settings, which a checkout's work never carries anywhere else."""

from pathlib import PurePosixPath
from typing import Final

#: Example env files a project shares on purpose.
ENV_FILE_EXAMPLES: Final = frozenset({"dist", "example", "sample", "template"})
#: Folders an editor or an agent keeps for the person at this machine, wherever they sit in the tree.
LOCAL_FOLDERS: Final = frozenset({".idea", ".vscode", ".fleet", ".zed"})
#: File names with the same role, wherever they sit: direnv's file and an agent's own local notes.
LOCAL_FILES: Final = frozenset({".envrc", "claude.local.md"})
LOCAL_SUFFIXES: Final = (".local.json", ".local.toml", ".local.yaml", ".local.yml")


def is_an_env_file(name: str) -> bool:
    if name == ".env" or name.endswith(".env"):
        return True
    return name.startswith(".env.") and name.removeprefix(".env.") not in ENV_FILE_EXAMPLES


def is_local_setting(relative: str) -> bool:
    """Whether the checkout-relative path *relative* names one machine's own settings, by name, in any case."""
    parts = [part.casefold() for part in PurePosixPath(relative).parts]
    if not parts:
        return False
    name = parts[-1]
    return (
        any(part in LOCAL_FOLDERS for part in parts[:-1])
        or name in LOCAL_FILES
        or name.endswith(LOCAL_SUFFIXES)
        or is_an_env_file(name)
    )
