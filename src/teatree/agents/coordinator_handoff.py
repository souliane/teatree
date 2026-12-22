"""Fit one coordinator turn into the live session's UTF-8 input budget."""

from teatree.agents.live_framing import MAX_INPUT_BYTES

_CONTEXT_FLOOR_BYTES = 4_096
_MESSAGE_CUT_LINE = "[the rest of this message did not fit the input limit]"
_CONTEXT_LEFT_OUT_LINE = "[more context left out: it did not fit the input limit]"


class HandoffInput:
    def __init__(self, *, message: str, state_read_line: str, required_sections: tuple[str, ...]) -> None:
        tail_prefix = f"\n\n{state_read_line}\n\nThe owner's message:\n"
        bounded_message = _bounded_message(message)
        self._tail = tail_prefix + bounded_message
        empty_capacity = MAX_INPUT_BYTES - len(tail_prefix.encode()) - len(_CONTEXT_LEFT_OUT_LINE.encode())
        self._remaining = empty_capacity - len(bounded_message.encode())
        # Capacity for one optional section in a turn with no message text or other optional context.
        self.maximum_optional_section_bytes = empty_capacity - sum(map(_section_bytes, required_sections)) - 1
        self._sections: list[str] = []
        self._omitted_context = False

    def include(self, section: str) -> bool:
        if self._omitted_context:
            return False
        size = _section_bytes(section)
        if size > self._remaining:
            self._omitted_context = True
            return False
        self._sections.append(section)
        self._remaining -= size
        return True

    def render(self) -> str:
        sections = [*self._sections, _CONTEXT_LEFT_OUT_LINE] if self._omitted_context else self._sections
        return "\n".join(sections) + self._tail


def _section_bytes(section: str) -> int:
    return len(section.encode()) + 1


def _bounded_message(message: str) -> str:
    encoded = message.encode()
    limit = MAX_INPUT_BYTES - _CONTEXT_FLOOR_BYTES
    if len(encoded) <= limit:
        return message
    suffix = f"\n{_MESSAGE_CUT_LINE}"
    return encoded[: limit - len(suffix.encode())].decode(errors="ignore") + suffix
