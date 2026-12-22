"""The decision objects a reaction calls, built as the scanners that made them are wired.

The scanner package cannot import the builders (a cycle), so ``incoming_event_handling`` registers them. An unregistered
kind raises: a reaction that silently skipped its decision would settle an event nothing had judged.
"""

from collections.abc import Callable
from dataclasses import dataclass, field

type Builder = Callable[[], list]


@dataclass
class _Registry:
    builders: dict[type, Builder] = field(default_factory=dict)


_REGISTRY = _Registry()


def register_deciders(kind: type, builder: Builder | None) -> Builder | None:
    """Register *builder* for *kind* (none removes it); the builder it replaced, so a caller can put it back."""
    previous = _REGISTRY.builders.get(kind)
    if builder is None:
        _REGISTRY.builders.pop(kind, None)
    else:
        _REGISTRY.builders[kind] = builder
    return previous


def deciders[S](kind: type[S]) -> list[S]:
    return _REGISTRY.builders[kind]()
