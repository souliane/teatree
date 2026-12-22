"""The secret store a test fills by hand: the entries it names, and a record of every key asked for."""

from collections.abc import Iterator, Mapping
from contextlib import contextmanager

from teatree.utils.secrets import use_store


class HeldEntries:
    label = "the entries this test holds"

    def __init__(self, entries: Mapping[str, str], default: str | None = None) -> None:
        self.entries = dict(entries)
        self.default = default
        self.reads: list[str] = []

    def read(self, key: str) -> str | None:
        self.reads.append(key)
        return self.entries.get(key, self.default)

    def write(self, key: str, value: str) -> bool:
        self.entries[key] = value
        return True

    def remove(self, key: str) -> bool:
        return self.entries.pop(key, None) is not None

    def names(self, prefix: str) -> frozenset[str]:
        return frozenset(name for name in self.entries if name.startswith(prefix))

    def remedy(self, key: str) -> str:
        return f"hold {key} in the test"


@contextmanager
def store_holding(entries: Mapping[str, str], *, default: str | None = None) -> Iterator[HeldEntries]:
    held = HeldEntries(entries, default)
    with use_store(held):
        yield held
