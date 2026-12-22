"""Live-harness isolation shared by the core and overlay suites.

A broker or worker socket a test starts answers every later ``LiveClient`` in its process, and by default it is
published in the host's control-DB volume, which a root CI job can write and every xdist worker then shares.
"""

import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from unittest.mock import patch

from teatree.agents import live_mailbox
from teatree.agents.live_mailbox import reset_shared_brokers
from teatree.agents.live_registry import reset_shared_registries
from teatree.loop.slack_answer.card_discussion import reset_card_discussion_senders


@contextmanager
def private_live_dir() -> Iterator[None]:
    with patch.object(live_mailbox, "live_dir", return_value=Path(tempfile.mkdtemp(prefix="t3-live-", dir="/tmp"))):
        yield


def reset_live_harness() -> None:
    reset_card_discussion_senders()
    reset_shared_brokers()
    reset_shared_registries()
