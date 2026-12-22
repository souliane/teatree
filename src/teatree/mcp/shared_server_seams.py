"""The seams a layer above teatree.mcp plugs into the worker's shared server; no SDK import, the CLI loads it."""

from collections.abc import Callable

_seams: dict[str, Callable[[], None]] = {}


def provide_shared_server_seam(name: str, register: Callable[[], None]) -> None:
    """*register* runs once, before the worker builds its shared server; a second *name* replaces the first."""
    _seams[name] = register


def register_shared_server_seams() -> None:
    for register in _seams.values():
        register()
