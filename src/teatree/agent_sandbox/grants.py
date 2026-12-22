"""One run's grant to use the bridge: a file named by the token's hash, so the book holds no usable token."""

import hashlib
import json
import secrets
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

TOKEN_BYTES = 32


@dataclass(frozen=True, slots=True)
class Grant:
    task_id: int
    mcp_flags: tuple[str, ...]
    expires_at: float
    env: tuple[tuple[str, str], ...] = ()
    ticket_refs: tuple[str, ...] = ()
    phase: str = ""
    ticket_pk: int | None = None
    checkouts: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class GrantScope:
    """What a run's grant is for: its ticket's row and references, its phase, and the checkouts that are its own."""

    ticket_refs: tuple[str, ...] = ()
    phase: str = ""
    ticket_pk: int | None = None
    checkouts: tuple[str, ...] = ()


NO_SCOPE = GrantScope()


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _name_of(token: str) -> str:
    return f"{token_hash(token)}.json"


class GrantBook:
    def __init__(self, directory: Path, clock: Callable[[], float] = time.time) -> None:
        self.directory = directory
        self._clock = clock

    def mint(
        self,
        *,
        task_id: int,
        mcp_flags: tuple[str, ...],
        lifetime_seconds: float,
        env: Mapping[str, str] | None = None,
        scope: GrantScope = NO_SCOPE,
    ) -> str:
        self.directory.mkdir(parents=True, exist_ok=True)
        self._sweep()
        token = secrets.token_urlsafe(TOKEN_BYTES)
        grant = {
            "task_id": task_id,
            "mcp_flags": list(mcp_flags),
            "expires_at": self._clock() + lifetime_seconds,
            "env": dict(env or {}),
            "ticket_refs": list(scope.ticket_refs),
            "phase": scope.phase,
            "ticket_pk": scope.ticket_pk,
            "checkouts": list(scope.checkouts),
        }
        self._write(token, grant)
        return token

    def add_checkout(self, token: str, checkout: Path) -> None:
        """The run starts in *checkout*, so it becomes one of the checkouts its grant names as its own."""
        path = self.directory / _name_of(token)
        try:
            grant = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        known = [str(entry) for entry in grant.get("checkouts", ())]
        grant["checkouts"] = list(dict.fromkeys([*known, str(checkout.resolve())]))
        self._write(token, grant)

    def _write(self, token: str, grant: Mapping[str, object]) -> None:
        staging = self.directory / f".{_name_of(token)}.tmp"
        staging.write_text(json.dumps(grant), encoding="utf-8")
        staging.chmod(0o644)
        staging.replace(self.directory / _name_of(token))

    def lookup(self, token: str) -> Grant | None:
        return self._read(self.directory / _name_of(token))

    def revoke(self, token: str) -> None:
        (self.directory / _name_of(token)).unlink(missing_ok=True)

    def _read(self, path: Path) -> Grant | None:
        try:
            raw = json.loads(path.read_text(encoding="utf-8"))
            grant = Grant(
                int(raw["task_id"]),
                tuple(raw["mcp_flags"]),
                float(raw["expires_at"]),
                tuple(sorted((str(name), str(value)) for name, value in raw["env"].items())),
                tuple(str(ref) for ref in raw.get("ticket_refs", ())),
                str(raw.get("phase", "")),
                None if raw.get("ticket_pk") is None else int(raw["ticket_pk"]),
                tuple(str(path) for path in raw.get("checkouts", ())),
            )
        except (OSError, ValueError, KeyError, TypeError):
            return None
        return grant if grant.expires_at > self._clock() else None

    def _sweep(self) -> None:
        for path in self.directory.glob("*.json"):
            if self._read(path) is None:
                path.unlink(missing_ok=True)
