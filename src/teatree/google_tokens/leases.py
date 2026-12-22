import datetime as dt
from dataclasses import dataclass, field
from typing import Protocol


class TokenUnavailableError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class TokenLease:
    access_token: str = field(repr=False)
    expires_at: dt.datetime


class TokenSource(Protocol):
    def read(self) -> TokenLease: ...
