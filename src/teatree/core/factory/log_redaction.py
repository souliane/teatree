from dataclasses import replace

from teatree.core.factory.log_sources import HIT_CHARS, LOOKAHEAD_CHARS, LogHit, LogQuery
from teatree.core.gates.privacy_gate import redact_for_local_display


def mentions(needle: str, *parts: str) -> bool:
    return needle.casefold() in " ".join(parts).casefold()


def _masked_excerpt(text: str) -> str:
    window = text[: HIT_CHARS + LOOKAHEAD_CHARS]
    masked = redact_for_local_display(window)
    # a secret the window cuts off stays unmasked at its very end, so a cut window never shows its last stretch
    unseen_tail = LOOKAHEAD_CHARS if len(window) < len(text) else 0
    return masked[: max(0, min(HIT_CHARS, len(masked) - unseen_tail))]


def shown(query: LogQuery, hit: LogHit) -> LogHit | None:
    if not mentions(query.text, hit.where, hit.text):
        return None
    masked = replace(hit, where=redact_for_local_display(hit.where), text=_masked_excerpt(hit.text))
    return masked if mentions(query.text, masked.where, masked.text) else None
