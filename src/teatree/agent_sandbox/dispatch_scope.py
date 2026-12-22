import os
import time
from collections.abc import Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from pathlib import Path

from teatree.agent_sandbox.placement import Seat


@dataclass(slots=True)
class RunScope:
    token: str
    context_path: Path
    e2e_login: str = field(default="", repr=False)
    e2e_tenant: str = ""
    e2e_exemption: str = ""
    not_handed: tuple[str, ...] = ()
    bridge_directory: Path | None = None
    started_at: float = field(default_factory=time.time)
    delivered_at: float | None = None
    checkout_path: Path | None = None
    seat: Seat | None = None
    #: The clones the run reads beside where it starts, looked up before its event loop begins.
    reads: tuple[Path, ...] = ()

    def reads_env(self, setting: str) -> dict[str, str]:
        return {setting: os.pathsep.join(map(str, self.reads))} if self.reads else {}

    @staticmethod
    def current() -> "RunScope | None":
        return _current.get()

    @contextmanager
    def entered(self) -> Generator[None]:
        marker = _current.set(self)
        try:
            yield
        finally:
            _current.reset(marker)


_current: ContextVar[RunScope | None] = ContextVar("factory_agent_run", default=None)


@dataclass(frozen=True, slots=True)
class GrantWithheld:
    reason: str
    deferred: bool

    @staticmethod
    def current() -> "GrantWithheld | None":
        return _withheld.get()

    @contextmanager
    def entered(self) -> Generator[None]:
        marker = _withheld.set(self)
        try:
            yield
        finally:
            _withheld.reset(marker)


_withheld: ContextVar[GrantWithheld | None] = ContextVar("factory_agent_grant_withheld", default=None)
