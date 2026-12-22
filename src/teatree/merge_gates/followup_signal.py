import logging
from collections.abc import Callable
from dataclasses import dataclass, replace

from teatree.loop.scanners.base import ScanSignal


def followup_signal(outcome: str, url: str, detail: str, *, status: str = "") -> ScanSignal:
    return ScanSignal(
        kind=f"factory_followup.{outcome}",
        summary=f"{url}: {detail}",
        payload={"mr_url": url, "status": status or detail},
    )


def at_head(signal: ScanSignal, head: str, *, confirmed: bool = False) -> ScanSignal:
    return (
        replace(signal, payload={**signal.payload, "head_sha": head, "head_confirmed": confirmed}) if head else signal
    )


def approved_wait(signal: ScanSignal, *, approved_green: bool | None) -> ScanSignal:
    return replace(signal, payload={**signal.payload, "approved_green": approved_green})


@dataclass(frozen=True, slots=True)
class DeferredFollowup:
    run: Callable[[], ScanSignal | None]
    head: str = ""
    approved_green: bool | None = None

    def then(self, conclude: Callable[[ScanSignal | None], ScanSignal | None]) -> "DeferredFollowup":
        return DeferredFollowup(lambda: conclude(self.run()), self.head)

    @staticmethod
    def attempt(url: str, action: "DeferredFollowup", *, log: logging.Logger) -> ScanSignal:
        try:
            return action.run() or followup_signal("waiting", url, "the queued work returned no decision")
        except Exception as exc:
            log.exception("own MR merge: the work for %s failed", url)
            return followup_signal("waiting", url, f"could not finish the queued work ({type(exc).__name__})")
