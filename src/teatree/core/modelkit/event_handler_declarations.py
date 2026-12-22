"""Event handlers an app adds, named by dotted path: naming one at boot imports nothing."""

_DECLARED: dict[str, None] = {}


def declare(dotted: str) -> None:
    _DECLARED[dotted] = None


def declared() -> tuple[str, ...]:
    return tuple(_DECLARED)
