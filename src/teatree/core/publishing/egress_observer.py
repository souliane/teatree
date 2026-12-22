"""What a preview learns of each colleague-surface channel post and each forge write: made or refused, where, why."""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum, StrEnum
from typing import Literal

from teatree.core.egress_transport import EgressKind, run_egress_transport
from teatree.types import RawAPIDict


class EgressOutcome(StrEnum):
    POSTED = "posted"
    UNCHANGED = "unchanged"
    REFUSED = "refused"

    @classmethod
    def from_response(cls, kind: EgressKind, response: RawAPIDict) -> "EgressOutcome":
        if response.get("ok"):
            return cls.POSTED
        if kind is EgressKind.REACTION and response.get("error") == "already_reacted":
            return cls.UNCHANGED
        return cls.REFUSED


@dataclass(frozen=True, slots=True)
class EgressDestination:
    """Where a Slack call landed — bundled so ``report_egress`` stays under the arg-count cap."""

    channel: str = ""
    thread: str = ""


_NO_DESTINATION = EgressDestination()


@dataclass(frozen=True, slots=True)
class EgressAttempt:
    target: str
    action: str
    kind: EgressKind
    outcome: EgressOutcome
    reason: str
    channel: str = ""
    thread: str = ""


type EgressObserver = Callable[[EgressAttempt], None]

_EGRESS_OBSERVER: ContextVar[EgressObserver | None] = ContextVar("on_behalf_egress_observer", default=None)


@contextmanager
def observe_on_behalf_egress(observer: EgressObserver) -> Generator[None]:
    token = _EGRESS_OBSERVER.set(observer)
    try:
        yield
    finally:
        _EGRESS_OBSERVER.reset(token)


def report_egress(
    target: str,
    action: str,
    kind: EgressKind,
    response: RawAPIDict,
    *,
    destination: EgressDestination = _NO_DESTINATION,
) -> RawAPIDict:
    if observer := _EGRESS_OBSERVER.get():
        outcome = EgressOutcome.from_response(kind, response)
        reason = (
            "all live checks passed" if outcome is EgressOutcome.POSTED else str(response.get("error") or "no response")
        )
        observer(
            EgressAttempt(
                target=target,
                action=action,
                kind=kind,
                outcome=outcome,
                reason=reason,
                channel=destination.channel,
                thread=destination.thread,
            ),
        )
    return response


class PreviewedWrite(Enum):
    """A forge write a preview recorded instead of making it."""

    PREVIEWED = "previewed"


def forge_write_or_preview[T](
    target: str, action: str, write: Callable[[], T]
) -> T | Literal[PreviewedWrite.PREVIEWED]:
    """Make the forge *write* through the egress transport; a preview records it as the would-be write and makes none.

    Returns what *write* returned, ``PreviewedWrite.PREVIEWED`` when a preview suppressed it.
    """
    written: list[T] = []

    def publish() -> RawAPIDict:
        written.append(write())
        return {"ok": True}

    report_egress(
        target, action, EgressKind.FORGE_WRITE, run_egress_transport(target, action, EgressKind.FORGE_WRITE, publish)
    )
    return written[0] if written else PreviewedWrite.PREVIEWED


@contextmanager
def reporting_egress_errors(
    target: str,
    action: str,
    kind: EgressKind,
    *,
    destination: EgressDestination = _NO_DESTINATION,
) -> Generator[None]:
    try:
        yield
    except Exception as exc:
        if observer := _EGRESS_OBSERVER.get():
            observer(
                EgressAttempt(
                    target=target,
                    action=action,
                    kind=kind,
                    outcome=EgressOutcome.REFUSED,
                    reason=" ".join(str(exc).splitlines()),
                    channel=destination.channel,
                    thread=destination.thread,
                ),
            )
        raise


__all__ = [
    "EgressAttempt",
    "EgressDestination",
    "EgressOutcome",
    "observe_on_behalf_egress",
    "report_egress",
    "reporting_egress_errors",
]
