"""The write guard, inside the writer: quick actions escaped, the cap counted, every write recorded."""

import logging
import os
import sqlite3
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Protocol

import httpx

from teatree.forge_writer.ledger import Caller, Entry, Ledger, Reservation
from teatree.forge_writer.limits import WriteLimits
from teatree.forge_writer.policy import UPLOAD_KIND, Admitted
from teatree.forge_writer.slack_log import SlackLog
from teatree.forge_writer.transport import may_have_gone_out
from teatree.forge_writer.venue import pinned_api
from teatree.forge_writes.quick_actions import neutralize_quick_actions
from teatree.utils.forge import note_url
from teatree.utils.write_landing import write_landed

logger = logging.getLogger(__name__)

STATE_DIR_SETTING = "FACTORY_FORGE_WRITER_STATE_DIR"
DEFAULT_STATE_DIR = "/var/lib/factory-forge-writer"
_API_SUFFIX = "/api/v4"


UNRECORDED_ATTRIBUTION = "the identity, receipts and grant of this write could not be recorded, so nothing was sent"


class WriteCapError(RuntimeError):
    pass


class UnrecordedAttributionError(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class GuardedWrite:
    admitted: Admitted
    project_path: str
    payload: object
    caller: Caller
    identity: str = ""
    written_as: str = ""


class WriteGuard(Protocol):
    @property
    def limits(self) -> WriteLimits: ...

    def write(self, write: GuardedWrite, send: Callable[[object], httpx.Response]) -> httpx.Response: ...

    def refused(self, *, project: str, item: str, kind: str, caller: Caller, reason: str) -> None: ...

    def record_after(self, *, project: str, item: str, kind: str, caller: Caller, written_as: str) -> bool: ...

    def latest(self, limit: int) -> list[Entry]: ...

    def log_problem(self) -> str: ...


def escape_text(payload: object) -> object:
    if not isinstance(payload, Mapping):
        return payload
    return {key: neutralize_quick_actions(value) if isinstance(value, str) else value for key, value in payload.items()}


@dataclass(frozen=True, slots=True)
class LedgerGuard:
    ledger: Ledger
    limits: WriteLimits
    web_base: str
    log: SlackLog | None = None

    def write(self, write: GuardedWrite, send: Callable[[object], httpx.Response]) -> httpx.Response:
        reservation = self.ledger.reserve(
            project=write.project_path,
            item=write.admitted.item,
            kind=write.admitted.kind,
            caller=write.caller,
            limits=self.limits,
        )
        if write.written_as:
            self._stamp(reservation, write.written_as)
        if reservation.refusal:
            self._announce()
            raise WriteCapError(reservation.refusal)
        try:
            response = send(escape_text(write.payload))
        except Exception as exc:
            close_out = self.ledger.unconfirm if may_have_gone_out(exc) else self.ledger.fail
            detail = f"{write.identity}: {type(exc).__name__}" if write.identity else type(exc).__name__
            self._record(close_out, reservation.row_id, detail)
            self._announce()
            raise
        if not write_landed(response.status_code):
            detail = (
                f"{write.identity}: HTTP {response.status_code}" if write.identity else f"HTTP {response.status_code}"
            )
            self._record(self.ledger.fail, reservation.row_id, detail)
        else:
            self._record(
                lambda row, url: self.ledger.land(row, url, reason=write.identity),
                reservation.row_id,
                self._link(write, response),
            )
        self._announce()
        return response

    def refused(self, *, project: str, item: str, kind: str, caller: Caller, reason: str) -> None:
        self.ledger.refuse(project=project, item=item, kind=kind, caller=caller, reason=reason)
        self._announce()

    def record_after(self, *, project: str, item: str, kind: str, caller: Caller, written_as: str) -> bool:
        return self.ledger.record_after(project=project, item=item, kind=kind, caller=caller, written_as=written_as)

    def latest(self, limit: int) -> list[Entry]:
        return self.ledger.latest(limit)

    def log_problem(self) -> str:
        return self.log.problem if self.log else ""

    def _announce(self) -> None:
        if self.log:
            self.log.announce()

    def _link(self, write: GuardedWrite, response: httpx.Response) -> str:
        if write.admitted.kind == UPLOAD_KIND:
            return ""
        if write.admitted.lane == "user":
            body = response.json()
            return str(body.get("web_url") or "") if isinstance(body, dict) else ""
        return f"{self.web_base}/{write.project_path}/-/{write.admitted.item}{_anchor(write.admitted.kind, response)}"

    def _stamp(self, reservation: Reservation, written_as: str) -> None:
        try:
            self.ledger.stamp(reservation.row_id, written_as)
        except sqlite3.Error as exc:
            if reservation.refusal:
                return
            self._record(self.ledger.withhold, reservation.row_id, f"{UNRECORDED_ATTRIBUTION} ({type(exc).__name__})")
            self._announce()
            raise UnrecordedAttributionError(UNRECORDED_ATTRIBUTION) from exc

    @staticmethod
    def _record(step: Callable[[int, str], None], row_id: int, detail: str) -> None:
        try:
            step(row_id, detail)
        except sqlite3.Error:
            logger.warning("the write went out but the ledger could not close out row %s", row_id, exc_info=True)


def _anchor(kind: str, response: httpx.Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return ""
    if kind == "discussion" and isinstance(body, dict):
        body = next(iter(body.get("notes") or []), None)
    elif kind not in {"note", "note_edit"}:
        return ""
    note_id = body.get("id") if isinstance(body, dict) else None
    return note_url("", note_id) if isinstance(note_id, int) else ""


def state_dir() -> Path:
    return Path(os.environ.get(STATE_DIR_SETTING) or DEFAULT_STATE_DIR)


@cache
def write_guard() -> WriteGuard:
    ledger = Ledger(state_dir() / "ledger.db")
    return LedgerGuard(
        ledger, WriteLimits.from_environment(), pinned_api().removesuffix(_API_SUFFIX), log=SlackLog(ledger)
    )
