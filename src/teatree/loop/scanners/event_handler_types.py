from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from pkgutil import resolve_name
from typing import TYPE_CHECKING

from teatree.loop.scanners.base import ScanSignal

if TYPE_CHECKING:
    from teatree.core.models.incoming_event import IncomingEvent


class HandlingOutcome(StrEnum):
    PROCESSED = "processed"
    RETRY = "retry"
    DEAD_LETTERED = "dead_lettered"
    DEFERRED = "deferred"
    SKIPPED = "skipped"


@dataclass(frozen=True, slots=True)
class EventHandler:
    source: str
    event_name: str
    loop: str
    handle: Callable[["IncomingEvent"], list[ScanSignal]]
    actions: frozenset[str] = frozenset()

    @property
    def name(self) -> str:
        handle = self.handle
        qualname = getattr(handle, "__qualname__", type(handle).__qualname__)
        return f"{self.loop}:{self.event_name}:{getattr(handle, '__module__', '')}.{qualname}"

    def matches(self, source: str, event_name: str, action: str) -> bool:
        return (source, event_name) == (self.source, self.event_name) and (not self.actions or action in self.actions)


ANY_ACTION = ""


class HandlerRegistry:
    def __init__(self, *, declarations: Callable[[], tuple[str, ...]] = tuple) -> None:
        self._by_triple: dict[tuple[str, str, str], EventHandler] = {}
        self._declarations = declarations
        self._imported: set[str] = set()

    def _register_declared(self) -> None:
        for dotted in self._declarations():
            if dotted not in self._imported:
                self.register(resolve_name(dotted))
                self._imported.add(dotted)

    def register(self, handler: EventHandler) -> None:
        # Django runs an app's ready() again when a test changes INSTALLED_APPS, so the same handler may come back.
        triples = [(handler.source, handler.event_name, action) for action in handler.actions or {ANY_ACTION}]
        if taken := [triple for triple in triples if self._by_triple.get(triple, handler) is not handler]:
            msg = f"handler for {taken[0]} already registered"
            raise ValueError(msg)
        self._by_triple.update(dict.fromkeys(triples, handler))

    def lookup(self, source: str, event_name: str, action: str) -> EventHandler | None:
        self._register_declared()
        specific = self._by_triple.get((source, event_name, action))
        return specific or self._by_triple.get((source, event_name, ANY_ACTION))

    def keys(self) -> frozenset[tuple[str, str]]:
        self._register_declared()
        return frozenset((source, event_name) for source, event_name, _ in self._by_triple)

    def events(self, source: str) -> frozenset[str]:
        self._register_declared()
        return frozenset(event_name for registered, event_name, _ in self._by_triple if registered == source)
