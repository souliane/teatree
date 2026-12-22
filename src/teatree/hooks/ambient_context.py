"""Strip injected wrappers before reading a prompt for owner intent or memory recall."""

import re

AMBIENT_STRIP_MAX_CHARS = 65536

# Let the first unfinished wrapper consume the tail so later openings never rescan it.
_WRAPPER = re.compile(
    r"<(system-reminder|command-message|command-name|command-args|local-command-stdout)\b"
    r"[^>]*(?:>.*?(?:</\1>|\Z)|\Z)",
    re.DOTALL | re.IGNORECASE,
)


def strip_ambient_context(prompt: str) -> str:
    """Keep the text outside complete wrappers, ignoring any truncated wrapper at the end."""
    return _WRAPPER.sub(" ", prompt[:AMBIENT_STRIP_MAX_CHARS]).strip()
