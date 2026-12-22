from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from teatree.project import find_project_root

__version__ = "0.0.1"

__all__ = ["__version__", "find_project_root"]


def __getattr__(name: str) -> Callable[[], Path | None]:
    # Lazy: the package init is on the path of every guarded git, which must not pay for the project and path modules.
    if name == "find_project_root":
        from teatree.project import find_project_root

        return find_project_root
    raise AttributeError(name)
