"""Read a pull request once to distinguish existence, eligibility to ship, and a failed read."""

from dataclasses import dataclass

from teatree.core.backend_protocols import CodeHostBackend, PrOpenState
from teatree.core.verify_by_reread import RereadOutcome, verify_by_reread

__all__ = ["verify_pr_exists"]


@dataclass(frozen=True, slots=True)
class PrVerification(RereadOutcome):
    state: PrOpenState = PrOpenState.UNKNOWN

    @property
    def is_open(self) -> bool:
        return self.state is PrOpenState.OPEN

    def open_refusal(self, url: str) -> str:
        reason = self.reason or f"request is {self.state}"
        return f"host.create_pr URL {url!r} failed verify-by-re-read: {reason}"


def verify_pr_exists(host: CodeHostBackend, url: str) -> PrVerification:
    """A closed or merged request exists. Only an open one can receive new work."""
    state = PrOpenState.UNKNOWN

    def observe() -> bool:
        nonlocal state
        state = PrOpenState(host.get_pr_open_state(pr_url=url))
        return state is not PrOpenState.UNKNOWN

    outcome = verify_by_reread(label=f"create_pr:{url}", reread=observe)
    return PrVerification(outcome.confirmed, outcome.reason, state)
