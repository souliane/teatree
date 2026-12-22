"""How an ask is shown: a scrubbed one-line title cut from its summary."""

from teatree.ops.models.owner_ask_errors import OwnerAskError
from teatree.owner_asks.owner_ask_pointer import SUMMARY_CHARACTERS
from teatree.utils.command_redaction import scrub

TITLE_CHARACTERS = 80


def headline(summary: str) -> str:
    first_line = next((line.strip() for line in summary.splitlines() if line.strip()), "")
    return scrub(first_line)[:TITLE_CHARACTERS]


def bounded_summary(summary: str) -> str:
    written = scrub(summary.strip())
    if len(written) > SUMMARY_CHARACTERS:
        msg = f"a summary is at most {SUMMARY_CHARACTERS} characters and this one has {len(written)}"
        raise OwnerAskError(msg)
    return written
