"""The credential one forge write goes out under when the identity ladder chose another login than its client's."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass

import httpx

_chosen: ContextVar[str] = ContextVar("chosen_write_credential", default="")


@contextmanager
def sent_as(token: str) -> Generator[None]:
    marker = _chosen.set(token)
    try:
        yield
    finally:
        _chosen.reset(marker)


def write_credential(own: str) -> str:
    return _chosen.get() or own


@dataclass(frozen=True, slots=True)
class SigningSend:
    """A send whose request carries :func:`write_credential`, so it goes out under the login :func:`sent_as` chose."""

    send: Callable[[object], httpx.Response]

    def __call__(self, payload: object) -> httpx.Response:
        return self.send(payload)
