"""TeaTree configuration. :mod:`teatree.config.facade` holds the package's names; the first read of one loads it.

Importing a submodule therefore loads that submodule alone, which the privileged git and the writer rules rely on
to read the repository declarations without the rest of the configuration.
"""

from importlib import import_module
from importlib.util import find_spec
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from teatree.config.facade import *  # noqa: F403 — the facade's __all__ is the one list of these names


def __getattr__(name: str) -> object:
    if find_spec(f"{__name__}.{name}") is not None:
        return import_module(f"{__name__}.{name}")
    facade = import_module(f"{__name__}.facade")
    if not hasattr(facade, name):
        message = f"module {__name__!r} has no attribute {name!r}"
        raise AttributeError(message)
    value = getattr(facade, name)
    if name != "DATA_DIR":  # resolved on every read, see ``teatree.paths``
        globals()[name] = value
    return value
