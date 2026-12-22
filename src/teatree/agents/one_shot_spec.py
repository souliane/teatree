"""The knobs of one clean-room model turn, apart from the turn so that naming them loads no model client."""

from dataclasses import dataclass


@dataclass(frozen=True, slots=True)
class OneShotSpec:
    """The knobs for one clean-room aux turn.

    *   ``system_prompt`` — the WHOLE system prompt for the turn (not appended to
        any preset). A tiny task instruction, not a skill bundle.
    *   ``tier`` — the abstract tier resolved to a concrete model id
        (:func:`~teatree.agents.model_tiering.resolve_tier`). Defaults to
        ``cheap`` — these are mechanical, sub-1-KB turns.
    *   ``max_turns`` — the hard turn cap (1 by default: one stateless answer).
    *   ``timeout_seconds`` bounds the seat wait and the turn. An overrun raises
        ``TimeoutError`` on the strict path and returns ``None`` on the best-effort path.
    *   ``standing_line`` overrides the overlay instruction prefixed to the system prompt.
        An empty string uses only the supplied prompt.
    *   ``persist_session`` controls whether the CLI saves its session.
    """

    system_prompt: str
    tier: str = "cheap"
    max_turns: int = 1
    timeout_seconds: float = 60.0
    standing_line: str | None = None
    persist_session: bool = True
