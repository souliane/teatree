"""Time limits and retries for the init role's steps, kept free of the CLI so every converge stage starts light."""

import signal
import threading
import time
from collections.abc import Callable, Generator
from contextlib import contextmanager

#: The pauses between the attempts of a network step whose result is missing.
NETWORK_RETRY_PAUSES = (5, 15, 45)


class AgentStepRefusedError(Exception):
    """The step ran and reported that it did not complete; its own output already says why."""


class AgentStepSkippedError(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class StepTimeoutError(Exception):
    """A step ran past its limit; the alarm interrupted it."""


@contextmanager
def deadline(seconds: float) -> Generator[None]:
    """Interrupt the step after ``seconds``; a child process `subprocess.run` waits on is killed with it."""
    if threading.current_thread() is not threading.main_thread():
        yield
        return

    def expire(_signum: int, _frame: object) -> None:
        message = f"ran past its {seconds:g}s limit"
        raise StepTimeoutError(message)

    previous = signal.signal(signal.SIGALRM, expire)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, previous)


def pause_before_retry(seconds: float) -> None:
    time.sleep(seconds)


def bounded(
    name: str, action: Callable[[], None], *, seconds: float, network: bool, complain: Callable[[str], None]
) -> Callable[[], None]:
    """The action under its time limit; a network step whose result is missing is tried again."""
    pauses = NETWORK_RETRY_PAUSES if network else ()

    def attempt() -> None:
        for pause in pauses:
            try:
                with deadline(seconds):
                    action()
            except (AgentStepRefusedError, StepTimeoutError) as missing:
                complain(f"factory-init: step={name} attempt failed ({missing or 'refused'}); retrying in {pause}s")
                pause_before_retry(pause)
            else:
                return
        with deadline(seconds):
            action()

    return attempt
