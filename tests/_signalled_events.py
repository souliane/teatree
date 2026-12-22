from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import patch

from teatree.core.models import IncomingEvent


@contextmanager
def signalled() -> Iterator[list[IncomingEvent]]:
    """The events the ingest entry point hands on without storing, as their reactions would receive them."""
    seen: list[IncomingEvent] = []
    with patch("teatree.loops.incoming_event_wake.signal_unstored_event", side_effect=seen.append):
        yield seen
