from dataclasses import dataclass, field
from typing import Any

from teatree.scan_signal import ScanSignal


class ActionRung:
    """String constants for ladder rungs (mirror ``SelfImproveFiring.Action``).

    Defined here (not in ``actions.py``) so detectors can declare their
    ``max_rung`` without importing the action ladder — keeps the
    detectors -> actions dependency one-directional.  The values are
    literal strings (not ``.value`` lookups on ``TextChoices``) because
    some static type-checkers narrow ``TextChoices.X.value`` to a
    ``tuple[Literal, Literal]`` and lose the ``str`` invariant the rest
    of the module needs.  ``test_ladder_constants_match_model_choices``
    asserts the strings stay aligned with the model choices.
    """

    LOG: str = "log"
    STATUSLINE: str = "statusline"
    SLACK: str = "slack"
    TICKET: str = "ticket"
    AUTO_FIX: str = "auto_fix"


@dataclass(frozen=True, slots=True)
class DetectorReport:
    """One detector observation, fully self-described.

    ``dedup_key`` is the canonical identity (see
    :func:`teatree.loop.self_improve.dedup.canonical_key`); same key +
    same ``state_hash`` is suppressed by cool-down. ``max_rung`` caps ordinary
    escalation; repair-first handling can open a ticket at the Slack rung.
    """

    detector: str
    dedup_key: str
    state_hash: str
    severity: str
    max_rung: str
    summary: str
    payload: dict[str, Any] = field(default_factory=dict)
    auto_fix: bool = False
    requested_rung: str = ActionRung.STATUSLINE

    def to_signal(self) -> ScanSignal:
        """Emit the ``ScanSignal`` the rendering layer reads.

        ``kind`` is prefixed with ``self_improve.`` so the dispatcher can
        route every self-improve signal through one branch without
        learning the detector inventory.
        """
        return ScanSignal(
            kind=f"self_improve.{self.detector}",
            summary=f"[self-improve] {self.summary}",
            payload={
                "detector": self.detector,
                "dedup_key": self.dedup_key,
                "state_hash": self.state_hash,
                "severity": self.severity,
                "max_rung": self.max_rung,
                "requested_rung": self.requested_rung,
                "auto_fix": self.auto_fix,
                **self.payload,
            },
        )
